import base64
import hashlib
import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).parents[1] / "src"))

from autodata_ingestion.source_connector_client import (
    SourceConnectorClient,
    SourceConnectorError,
    source_connector_registry,
)
from autodata_ingestion.catalog_service import (
    CacheFirstCatalogService,
    CatalogRequest,
    _SourceCatalogProvider,
    _configured_catalog_providers,
    _merge_rows,
    _persist_resolved_catalog_rows,
)
from autodata_ingestion.catalog_years import _read_year_pages
from autodata_ingestion.catalog_sync import _iter_catalog_rows
from autodata_ingestion import catalog_sync, catalog_years
from autodata_ingestion.banktwo_connector import BanktwoConnector


class _Response:
    def __init__(self, body, *, url, status=200, headers=None):
        self.payload = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.url = url
        self.status = status
        self.headers = headers or {"Content-Type": "application/json"}
        self.offset = 0

    def read(self, limit=-1):
        result = self.payload[self.offset:] if limit < 0 else self.payload[self.offset:self.offset + limit]
        self.offset += len(result)
        return result

    def read1(self, limit=-1):
        return self.read(limit)

    def geturl(self):
        return self.url

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


def _envelope(provider="bankone", **extra):
    return {
        "request_id": "00000000-0000-4000-8000-000000000001",
        "provider": provider,
        "source_revision": "revision-1",
        "fetched_at": "2026-10-08T12:00:00Z",
        **extra,
    }


def _html_article_envelope(**extra):
    content = '<p><mtr-doc-link id="fixture-link">Fixture Procedure</mtr-doc-link></p>'
    return _envelope(**{
        "kind": "article", "media_type": "text/html", "content": content,
        "sha256": hashlib.sha256(content.encode()).hexdigest(),
        **extra,
    })


class SourceConnectorClientTests(unittest.TestCase):
    def test_closed_connection_catalog_body_remains_readable_with_deadline(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from threading import Thread

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                body = json.dumps(_envelope(
                    scope="years", items=[{"year": 2027, "opaque_ref": "year-2027", "label": "2027"}],
                    complete=True, next_cursor=None,
                )).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Connection", "close")
                if self.framing == "chunked":
                    self.send_header("Transfer-Encoding", "chunked")
                    wire_body = f"{len(body):x}\r\n".encode() + body + b"\r\n0\r\n\r\n"
                else:
                    self.send_header("Content-Length", str(len(body)))
                    wire_body = body
                self.end_headers()
                self.wfile.write(wire_body)
                self.wfile.flush()

            def log_message(self, *args):
                pass

        class BackgroundBudget:
            def before_request(self):
                return 1.0

            def remaining(self):
                return 1.0

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        client = SourceConnectorClient(f"http://127.0.0.1:{server.server_port}", provider="bankone")
        try:
            for framing in ("fixed", "chunked"):
                Handler.framing = framing
                with self.subTest(framing=framing, path="foreground"):
                    page = client.catalog("years", cursor=framing)
                    self.assertTrue(page.complete)
                    self.assertEqual([row["year"] for row in page.body["items"]], [2027])
                with self.subTest(framing=framing, path="bounded"):
                    page = client.catalog("years", cursor=framing, timeout=1.0)
                    self.assertTrue(page.complete)
                    self.assertEqual([row["year"] for row in page.body["items"]], [2027])
                with self.subTest(framing=framing, path="background"):
                    # Use the real background adapter, including deadline propagation.
                    provider = _SourceCatalogProvider(client, deepening_control=BackgroundBudget())
                    result = provider.resolve_catalog(CatalogRequest(2027, "unknown", "unknown", "US", scope="years"))
                    self.assertTrue(result["complete"])
                    self.assertEqual([row["year"] for row in result["rows"]], [2027])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(2)

    def test_catalog_deadline_interrupts_trickled_chunk_framing(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from threading import Event, Thread
        import time

        stopped = Event()
        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                body = json.dumps(_envelope(scope="years", items=[], complete=True, next_cursor=None)).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                framing = f"{len(body):x};delay=123456789abcdef\r\n".encode()
                try:
                    for value in framing:
                        self.wfile.write(bytes([value]))
                        self.wfile.flush()
                        if stopped.wait(0.04):
                            return
                    self.wfile.write(body + b"\r\n0\r\n\r\n")
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    pass

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        client = SourceConnectorClient(f"http://127.0.0.1:{server.server_port}")
        try:
            started = time.monotonic()
            with self.assertRaises(SourceConnectorError) as caught:
                client.catalog("years", timeout=0.1)
            self.assertEqual(caught.exception.code, "UPSTREAM_UNAVAILABLE")
            self.assertLess(time.monotonic() - started, 0.4)
        finally:
            stopped.set()
            server.shutdown()
            server.server_close()
            thread.join(2)

    def test_catalog_deadline_stops_trickling_response_body(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from threading import Event, Thread
        import time

        stopped = Event()
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                body = json.dumps(_envelope(scope="years", items=[], complete=True, next_cursor=None)).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                try:
                    for offset in range(0, len(body), 8):
                        self.wfile.write(body[offset:offset + 8])
                        self.wfile.flush()
                        if stopped.wait(0.04):
                            break
                except (BrokenPipeError, ConnectionResetError):
                    pass

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        client = SourceConnectorClient(f"http://127.0.0.1:{server.server_port}")
        try:
            started = time.monotonic()
            with self.assertRaises(SourceConnectorError) as caught:
                client.catalog("years", timeout=0.1)
            self.assertEqual(caught.exception.code, "UPSTREAM_UNAVAILABLE")
            self.assertLess(time.monotonic() - started, 0.5)
        finally:
            stopped.set()
            server.shutdown()
            server.server_close()
            thread.join(2)

    def test_catalog_timeout_is_per_request_and_preserves_client_default(self):
        timeouts = []

        def capture(request, timeout):
            timeouts.append(timeout)
            return _Response(_envelope(scope="years", items=[], complete=True, next_cursor=None), url=request.full_url)

        client = SourceConnectorClient("https://bankone.test", timeout=25, opener=capture)
        client.catalog("years", timeout=2)
        client.catalog("years", timeout=120)
        client.catalog("years")
        for actual, expected in zip(timeouts, (2, 25, 25), strict=True):
            self.assertAlmostEqual(actual, expected, delta=0.01)
        self.assertEqual(client.timeout, 25)

    def test_managed_keys_reach_only_the_matching_bank_and_override_legacy_tokens(self):
        env = {
            "AUTODATA_BANKONE_API_KEY": "managed-one-test",
            "AUTODATA_BANKTWO_API_KEY": "managed-two-test",
            "BANKONE_API_TOKEN": "legacy-one-test",
            "BANKTWO_API_TOKEN": "legacy-two-test",
        }
        with patch.dict("os.environ", env, clear=True):
            registry = source_connector_registry(include_defaults=True)
        for provider, client in registry.items():
            def capture(request, timeout, provider=provider):
                self.assertEqual(request.full_url, f"https://cars.tk/{provider}/v1/capabilities")
                expected = "managed-one-test" if provider == "bankone" else "managed-two-test"
                self.assertEqual(request.get_header("Authorization"), f"Bearer {expected}")
                return _Response(_envelope(provider, capabilities=["catalog"]), url=request.full_url)
            client._opener = capture
            self.assertEqual(client.capabilities().provider, provider)

    def test_blank_managed_key_uses_only_its_own_legacy_token(self):
        env = {
            "AUTODATA_BANKONE_API_KEY": " ",
            "BANKONE_API_TOKEN": "legacy-one-test",
            "AUTODATA_BANKTWO_API_KEY": "managed-two-test",
        }
        def capture(request, timeout):
            self.assertEqual(request.get_header("Authorization"), "Bearer legacy-one-test")
            return _Response(_envelope(capabilities=["catalog"]), url=request.full_url)
        with patch.dict("os.environ", env, clear=True):
            client = source_connector_registry(include_defaults=True)["bankone"]
        client._opener = capture
        client.capabilities()

    def test_banktwo_custom_origin_facade_uses_the_managed_banktwo_key(self):
        def capture(request, timeout):
            self.assertEqual(request.get_header("Authorization"), "Bearer managed-two-test")
            return _Response(_envelope("banktwo", capabilities=["catalog"]), url=request.full_url)
        with patch.dict("os.environ", {"AUTODATA_BANKTWO_API_KEY": "managed-two-test"}, clear=True):
            connector = BanktwoConnector("http://127.0.0.1:4202", opener=capture)
        self.assertEqual(connector.client.capabilities().provider, "banktwo")

    def test_public_bank_routes_are_bound_to_the_requested_provider(self):
        client = SourceConnectorClient("https://cars.tk/banktwo/")
        self.assertEqual(client.provider, "banktwo")
        self.assertEqual(client.base_url, "https://cars.tk/banktwo")
        for base in ("https://cars.tk/banktwo", "https://cars.tk/bankone/v1", "https://other.test/bankone"):
            with self.subTest(base=base), self.assertRaises(ValueError):
                SourceConnectorClient(base, provider="bankone")

    def test_registry_uses_separate_origins_and_tokens(self):
        env = {
            "BANKONE_BASE_URL": "https://bankone.cars.tk",
            "BANKTWO_BASE_URL": "https://banktwo.cars.tk",
            "BANKONE_API_TOKEN": "one-secret",
            "BANKTWO_API_TOKEN": "two-secret",
        }
        with patch.dict("os.environ", env, clear=True):
            registry = source_connector_registry()
        self.assertEqual(set(registry), {"bankone", "banktwo"})
        self.assertEqual(registry["bankone"].base_url, "https://bankone.cars.tk")
        self.assertEqual(registry["banktwo"].base_url, "https://banktwo.cars.tk")
        with patch.dict("os.environ", env, clear=True):
            providers = _configured_catalog_providers()
        self.assertEqual([provider.client.provider for provider in providers], ["bankone", "banktwo"])

    def test_partial_catalog_keeps_cursor_and_request_scope(self):
        calls = []

        def open_request(request, timeout):
            calls.append((request.full_url, timeout))
            return _Response(_envelope(scope="models", complete=False, next_cursor="next-2", items=[{
                "opaque_ref": "vehicle/model/1", "label": "Sedan", "year": 2020,
                "make": "Example", "model": "Sedan",
            }]), url=request.full_url)

        client = SourceConnectorClient("https://bankone.cars.tk", provider="bankone", opener=open_request)
        page = client.catalog("models", {"year": 2020, "make": "Example"}, cursor="first/1")
        self.assertFalse(page.complete)
        self.assertEqual(page.next_cursor, "next-2")
        self.assertEqual(page.persisted_provider, "autoapi")
        self.assertIn("cursor=first%2F1", calls[0][0])

    def test_ambiguous_resolution_and_article_order_are_preserved(self):
        selector = {"year": 2020, "make": "Example", "model": "Sedan"}
        resolution = _envelope(selector=selector, candidates=[
            {"opaque_ref": "car:1", "label": "Base", "confidence": 0.8},
            {"opaque_ref": "car:2", "label": "Sport", "confidence": 0.8},
        ])
        articles = _envelope(complete=True, articles=[
            {"opaque_ref": "article:2", "title": "Second", "resource_ref": "resource:2"},
            {"opaque_ref": "article:1", "title": "First", "resource_ref": "resource:1"},
        ])
        responses = [resolution, articles]
        client = SourceConnectorClient(
            "https://bankone.cars.tk", provider="bankone",
            opener=lambda request, timeout: _Response(responses.pop(0), url=request.full_url),
        )
        resolved = client.resolve_vehicle(selector)
        listed = client.list_articles("car:1")
        self.assertEqual([item["opaque_ref"] for item in resolved.body["candidates"]], ["car:1", "car:2"])
        self.assertEqual([item["resource_ref"] for item in listed.body["articles"]], ["resource:2", "resource:1"])

    def test_only_banktwo_article_continuations_request_larger_pages(self):
        calls = []

        def capture(request, timeout):
            calls.append((parse_qs(urlsplit(request.full_url).query), request.get_header("Prefer")))
            return _Response(_envelope(provider, complete=True, articles=[]), url=request.full_url)

        for provider, max_bytes in (("banktwo", 20_000_000), ("bankone", 20_000_000), ("banktwo", 2_000_000)):
            client = SourceConnectorClient(
                f"https://{provider}.cars.tk", provider=provider, max_bytes=max_bytes, opener=capture,
            )
            client.list_articles("vehicle:1")
            client.list_articles("vehicle:1", cursor="position/100")
        self.assertEqual(calls, [
            ({}, None),
            ({"cursor": ["position/100"]}, "max-page-size=500"),
            ({}, None),
            ({"cursor": ["position/100"]}, None),
            ({}, None),
            ({"cursor": ["position/100"]}, None),
        ])

    def test_resource_keeps_exact_bytes_sha_and_locator(self):
        payload = b"\x89PNG\r\n\x1a\nsource bytes"
        digest = hashlib.sha256(payload).hexdigest()
        source = _envelope(
            kind="asset", media_type="image/png", content_base64=base64.b64encode(payload).decode(),
            sha256=digest, source_locator="https://bankone.cars.tk/source/item/42",
        )
        client = SourceConnectorClient(
            "https://bankone.cars.tk", provider="bankone",
            opener=lambda request, timeout: _Response(source, url=request.full_url),
        )
        resource = client.read_resource("asset/1").to_source_resource()
        self.assertEqual(resource.payload, payload)
        self.assertEqual(resource.content_sha256, digest)
        self.assertEqual(resource.source_version, "revision-1")
        self.assertEqual(resource.locator, source["source_locator"])
        self.assertEqual(resource.metadata["provider"], "autoapi")

    def test_authenticated_bankone_html_keeps_article_link_bindings_as_metadata(self):
        target = hashlib.sha256(b"fixture-catalog-reference").hexdigest()
        # Distinct authored IDs may point to the same article.
        bindings = [{"source_id_sha256": f"{index:064x}", "target_ref_sha256": target} for index in range(128)]

        for selected in (None, [], bindings):
            with self.subTest(count=None if selected is None else len(selected)):
                source = _html_article_envelope(
                    **({"article_link_bindings": selected} if selected is not None else {}),
                )

                def opener(request, timeout):
                    self.assertEqual(request.get_header("Authorization"), "Bearer fixture")
                    self.assertEqual(request.get_header("Prefer"), 'include="article-link-bindings"')
                    return _Response(source, url=request.full_url)

                client = SourceConnectorClient("https://bankone.cars.tk", token="fixture",
                                               provider="bankone", opener=opener)
                resource = client.read_resource("fixture-article").to_source_resource()
                self.assertEqual(resource.payload, source["content"].encode())
                self.assertEqual(resource.content_sha256, source["sha256"])
                if selected is None:
                    self.assertNotIn("article_link_bindings", resource.metadata)
                else:
                    self.assertEqual(resource.metadata["article_link_bindings"], selected)

        source = _html_article_envelope()
        legacy = SourceConnectorClient(
            "https://bankone.cars.tk", provider="bankone",
            opener=lambda request, timeout: _Response(source, url=request.full_url),
        ).read_resource("fixture-article").to_source_resource()
        self.assertEqual(legacy.payload, source["content"].encode())
        self.assertNotIn("article_link_bindings", legacy.metadata)

    def test_article_link_preference_leaves_other_requests_unchanged(self):
        cases = (
            ("bankone", "fixture", "capabilities", _envelope(capabilities=["resource_read"])),
            ("bankone", None, "read_resource", _html_article_envelope()),
            ("banktwo", "fixture", "read_resource", _html_article_envelope(provider="banktwo")),
            (None, "fixture", "read_resource", _html_article_envelope()),
        )
        for provider, token, operation, source in cases:
            with self.subTest(provider=provider, token=bool(token), operation=operation):
                def opener(request, timeout):
                    self.assertIsNone(request.get_header("Prefer"))
                    self.assertEqual(request.get_header("Accept"), "application/json, application/octet-stream")
                    self.assertEqual(request.get_header("Authorization"), "Bearer fixture" if token else None)
                    return _Response(source, url=request.full_url)

                client = SourceConnectorClient(f"https://{provider or 'bankone'}.cars.tk", token=token,
                                               provider=provider, opener=opener)
                if operation == "read_resource":
                    resource = client.read_resource("fixture-article").to_source_resource()
                    self.assertNotIn("article_link_bindings", resource.metadata)
                else:
                    self.assertEqual(client.capabilities().body["capabilities"], ["resource_read"])

    def test_article_link_bindings_require_authenticated_bankone_html_article(self):
        bindings = [{"source_id_sha256": "a" * 64, "target_ref_sha256": "b" * 64}]
        cases = (
            ("unauthenticated", "bankone", None, {}),
            ("unbound provider", None, "fixture", {}),
            ("other provider", "banktwo", "fixture", {"provider": "banktwo"}),
            ("labor", "bankone", "fixture", {"kind": "labor"}),
            ("text", "bankone", "fixture", {"kind": "text"}),
            ("non-HTML", "bankone", "fixture", {"media_type": "application/hal+json"}),
            ("parameterized HTML", "bankone", "fixture", {"media_type": "text/html; charset=utf-8"}),
        )
        for case, provider, token, fields in cases:
            with self.subTest(case=case):
                source = _html_article_envelope(article_link_bindings=bindings, **fields)
                client = SourceConnectorClient(
                    f"https://{provider or 'bankone'}.cars.tk", token=token, provider=provider,
                    opener=lambda request, timeout: _Response(source, url=request.full_url),
                )
                with self.assertRaises(SourceConnectorError) as caught:
                    client.read_resource("fixture-article")
                self.assertEqual(caught.exception.code, "INVALID_UPSTREAM_RESPONSE")

    def test_article_link_bindings_reject_invalid_shape_and_duplicate_source(self):
        binding = {"source_id_sha256": "a" * 64, "target_ref_sha256": "b" * 64}
        cases = (
            ("null", None),
            ("not a list", binding),
            ("missing key", [{"source_id_sha256": "a" * 64}]),
            ("raw identifier", [{**binding, "source_id": "fixture-link"}]),
            ("raw target", [{**binding, "target_ref_sha256": "https://example.invalid/procedure"}]),
            ("uppercase hash", [{**binding, "source_id_sha256": "A" * 64}]),
            ("wrong length", [{**binding, "source_id_sha256": "a" * 63}]),
            ("trailing newline", [{**binding, "target_ref_sha256": "b" * 64 + "\n"}]),
            ("non-string hash", [{**binding, "target_ref_sha256": None}]),
            ("duplicate source", [binding, {**binding, "target_ref_sha256": "c" * 64}]),
            ("too many distinct IDs", [{**binding, "source_id_sha256": f"{index:064x}"} for index in range(129)]),
        )
        for case, bindings in cases:
            with self.subTest(case=case):
                source = _html_article_envelope(article_link_bindings=bindings)
                client = SourceConnectorClient(
                    "https://bankone.cars.tk", token="fixture", provider="bankone",
                    opener=lambda request, timeout: _Response(source, url=request.full_url),
                )
                with self.assertRaises(SourceConnectorError) as caught:
                    client.read_resource("fixture-article")
                self.assertEqual(caught.exception.code, "INVALID_UPSTREAM_RESPONSE")

    def test_binary_octet_stream_requires_headers_and_valid_hash(self):
        payload = b"binary evidence"
        digest = hashlib.sha256(payload).hexdigest()
        headers = {
            "Content-Type": "application/octet-stream",
            "X-Request-Id": "00000000-0000-4000-8000-000000000001",
            "X-Provider": "banktwo", "X-Source-Revision": "rev-2",
            "X-Fetched-At": "2026-10-08T12:00:00Z",
            "X-Source-Locator": "https://banktwo.cars.tk/source/asset/1",
            "X-Source-Sha256": digest, "X-Source-Media-Type": "image/png",
        }
        for provider, persisted, token in (("bankone", "autoapi", "fixture"), ("banktwo", "autoapitwo", None)):
            with self.subTest(provider=provider, authenticated=bool(token)):
                response_headers = {**headers, "X-Provider": provider,
                                    "X-Source-Locator": f"https://{provider}.cars.tk/source/asset/1"}

                def opener(request, timeout):
                    self.assertEqual(request.get_header("Accept"), "application/json, application/octet-stream")
                    return _Response(payload, url=request.full_url, headers=response_headers)

                client = SourceConnectorClient(f"https://{provider}.cars.tk", token=token,
                                               provider=provider, opener=opener)
                resource = client.read_resource("asset:1").to_source_resource()
                self.assertEqual(resource.payload, payload)
                self.assertEqual(resource.content_sha256, digest)
                self.assertEqual(resource.metadata["provider"], persisted)
                self.assertNotIn("article_link_bindings", resource.metadata)

    def test_rejects_redirect_oversize_mismatched_provider_and_corrupt_hash(self):
        base = "https://bankone.cars.tk"
        valid = _envelope(capabilities=["catalog"])
        cases = [
            (_Response(valid, url="https://other.example/v1/capabilities"), "INVALID_UPSTREAM_RESPONSE"),
            (_Response(valid, url=base + "/v1/capabilities", headers={"Content-Type": "application/json", "Content-Length": "999999999"}), "INVALID_UPSTREAM_RESPONSE"),
            (_Response(_envelope("banktwo", capabilities=["catalog"]), url=base + "/v1/capabilities"), "INVALID_UPSTREAM_RESPONSE"),
        ]
        for response, code in cases:
            with self.subTest(response=response):
                client = SourceConnectorClient(base, provider="bankone", opener=lambda _request, timeout: response)
                with self.assertRaises(SourceConnectorError) as caught:
                    client.capabilities()
                self.assertEqual(caught.exception.code, code)
        resource = _envelope(kind="article", media_type="text/plain", content="text", sha256="0" * 64)
        client = SourceConnectorClient(base, provider="bankone", opener=lambda request, timeout: _Response(resource, url=request.full_url))
        with self.assertRaises(SourceConnectorError):
            client.read_resource("article:1")
        secret_locator = _envelope(
            kind="article", media_type="text/plain", content="safe",
            sha256=hashlib.sha256(b"safe").hexdigest(),
            source_locator="https://upstream.example/item?token=secret",
        )
        client = SourceConnectorClient(base, provider="bankone", opener=lambda request, timeout: _Response(secret_locator, url=request.full_url))
        with self.assertRaises(SourceConnectorError):
            client.read_resource("article:1")

    def test_http_failures_have_stable_redacted_errors(self):
        token = "top-secret-token"
        def reject(request, timeout):
            self.assertEqual(request.get_header("Authorization"), "Bearer " + token)
            raise HTTPError(request.full_url, 429, "upstream token leaked", {}, None)
        client = SourceConnectorClient("https://bankone.cars.tk", token=token, opener=reject)
        with self.assertRaises(SourceConnectorError) as caught:
            client.capabilities()
        self.assertEqual(caught.exception.code, "RATE_LIMITED")
        self.assertTrue(caught.exception.retryable)
        self.assertNotIn(token, str(caught.exception))
        client = SourceConnectorClient("https://bankone.cars.tk", opener=lambda request, timeout: (_ for _ in ()).throw(URLError("token leak")))
        with self.assertRaises(SourceConnectorError) as caught:
            client.capabilities()
        self.assertEqual(caught.exception.code, "UPSTREAM_UNAVAILABLE")
        self.assertNotIn("token leak", str(caught.exception))

    def test_disabled_provider_deployment_is_bounded_upstream_outage(self):
        def disabled(request, timeout):
            raise HTTPError(request.full_url, 402, "deployment disabled", {}, None)

        client = SourceConnectorClient("https://bankone.cars.tk", opener=disabled)
        with self.assertRaises(SourceConnectorError) as caught:
            client.capabilities()
        self.assertEqual(caught.exception.code, "UPSTREAM_UNAVAILABLE")
        self.assertEqual(caught.exception.status, 402)
        self.assertTrue(caught.exception.retryable)

    def test_rejects_unsafe_origins_and_refs(self):
        for base in ("https://user:password@bankone.cars.tk", "https://bankone.cars.tk/path", "http://bankone.cars.tk"):
            with self.subTest(base=base), self.assertRaises(ValueError):
                SourceConnectorClient(base)
        client = SourceConnectorClient("https://bankone.cars.tk")
        with self.assertRaises(ValueError):
            client.read_resource("..")

    def test_catalog_call_site_uses_v1_pages_and_preserves_legacy_mapping(self):
        calls = []
        pages = [
            _envelope("banktwo", scope="configurations", complete=False, next_cursor="page-2", items=[{
                "opaque_ref": "car:1", "label": "2020 Example Sedan Base", "year": 2020,
                "make": "Example", "model": "Sedan", "configuration": "Base",
            }]),
            _envelope("banktwo", scope="configurations", complete=True, items=[{
                "opaque_ref": "car:2", "label": "2020 Example Sedan Sport", "year": 2020,
                "make": "Example", "model": "Sedan", "configuration": "Sport",
            }]),
        ]

        def open_request(request, timeout):
            calls.append(request.full_url)
            return _Response(pages.pop(0), url=request.full_url)

        provider = _SourceCatalogProvider(SourceConnectorClient(
            "https://banktwo.cars.tk", provider="banktwo", opener=open_request,
        ))
        result = provider.resolve_catalog(CatalogRequest(2020, "Example", "Sedan", scope="configurations"))
        self.assertTrue(result["complete"])
        self.assertEqual(len(result["rows"]), 2)
        self.assertEqual(result["rows"][0]["provider_mappings"][0]["provider"], "autoapitwo")
        self.assertEqual(result["rows"][0]["provider_mappings"][0]["entity_type"], "car")
        self.assertEqual(result["rows"][0]["provider_mappings"][0]["provider_id"], "car:1")
        self.assertIn("cursor=page-2", calls[1])

    def test_sparse_catalog_keeps_explicit_market_and_preserves_unknowns(self):
        for scope in ("makes", "models"):
            with self.subTest(scope=scope):
                items = []
                for i, market in enumerate((" us ", "PH", None, "North America", "NA", "ZZ")):
                    row = {"opaque_ref": f"option:{i}", "label": f"choice {i}", "year": 2024}
                    if scope == "makes":
                        row["make"] = f"choice {i}"
                    else:
                        row.update(make="Example", model=f"choice {i}")
                    if market is not None:
                        row["region"] = market
                    items.append(row)
                payload = _envelope("banktwo", scope=scope, complete=True, items=items)

                def open_request(request, timeout):
                    self.assertNotIn("region=", request.full_url)
                    return _Response(payload, url=request.full_url)

                converter = _SourceCatalogProvider(SourceConnectorClient(
                    "https://banktwo.cars.tk", provider="banktwo", opener=open_request,
                ))
                request = CatalogRequest(2024, "Example", "unknown", region="US", scope=scope)
                result = converter.resolve_catalog(request)
                self.assertTrue(result["complete"])
                name = "make" if scope == "makes" else "model"
                self.assertEqual([(row[name], row.get("source_region")) for row in result["rows"]],
                                 [("choice 0", "US"), ("choice 2", None), ("choice 3", None),
                                  ("choice 4", None), ("choice 5", None)])

    def test_banktwo_public_selector_ids_resolve_exact_source_labels(self):
        cases = (
            ("models", {"year": 2020, "make": "ford"}, "models", "Ford", None),
            ("configurations", {"year": 2020, "make": "ford", "model": "figo mexico"}, "configurations", "Ford", "Figo (MEXICO)"),
        )
        for scope, selector, expected_scope, make, model in cases:
            with self.subTest(scope=scope):
                calls = []

                def open_request(request, timeout):
                    parsed = urlsplit(request.full_url)
                    current = parsed.path.rsplit("/", 1)[1]
                    query = parse_qs(parsed.query)
                    calls.append((current, query))
                    if current == "makes":
                        items = [{"opaque_ref": "make:ford", "label": "Ford", "year": 2020, "make": "Ford"}]
                    elif query.get("make") != ["Ford"]:
                        return _Response({}, status=404, url=request.full_url)
                    elif current == "models":
                        items = [{"opaque_ref": "model:figo", "label": "Figo (MEXICO)", "year": 2020, "make": "Ford", "model": "Figo (MEXICO)"}]
                    elif query.get("model") == ["Figo (MEXICO)"]:
                        items = [{"opaque_ref": "car:figo", "label": "Figo 1.5L", "year": 2020, "make": "Ford", "model": "Figo (MEXICO)", "engine": "1.5L"}]
                    else:
                        return _Response({}, status=404, url=request.full_url)
                    return _Response(_envelope("banktwo", scope=current, complete=True, items=items), url=request.full_url)

                client = SourceConnectorClient("https://banktwo.test", provider="banktwo", opener=open_request)
                page = client.catalog(scope, selector)
                self.assertTrue(page.complete)
                self.assertEqual(page.body["items"][0]["make"], make)
                self.assertEqual(calls[-1][0], expected_scope)
                if model:
                    self.assertEqual(page.body["items"][0]["model"], model)
                    self.assertEqual(calls[-1][1]["model"], [model])

    def test_banktwo_label_lookup_rejects_ambiguous_matches(self):
        for names, code in ((("F-150", "F 150"), "AMBIGUOUS"),):
            with self.subTest(names=names):
                def open_request(request, timeout):
                    if "/makes?" not in request.full_url:
                        return _Response({}, status=404, url=request.full_url)
                    items = [{"opaque_ref": f"make:{index}", "label": name, "year": 2020, "make": name} for index, name in enumerate(names)]
                    return _Response(_envelope("banktwo", scope="makes", complete=True, items=items), url=request.full_url)

                client = SourceConnectorClient("https://banktwo.test", provider="banktwo", opener=open_request)
                with self.assertRaises(SourceConnectorError) as caught:
                    client.catalog("models", {"year": 2020, "make": "f 150"})
                self.assertEqual(caught.exception.code, code)

    def test_owned_banktwo_models_reuse_exact_labels_from_a_complete_parent_read(self):
        from autodata_ingestion import catalog_service
        from autodata_ingestion.selector_job import SelectorJobControl

        calls = []

        def open_request(request, timeout):
            parsed = urlsplit(request.full_url)
            scope = parsed.path.rsplit("/", 1)[1]
            query = parse_qs(parsed.query)
            calls.append((scope, query.get("make", query.get("cursor", []))))
            if scope == "makes":
                last = "cursor" in query
                names = ("Toyota", "F 150") if last else ("Ford", "F-150")
                items = [{"opaque_ref": f"make:{name}", "label": name, "year": 2020, "make": name} for name in names]
                response = _envelope("banktwo", scope=scope, complete=last, items=items,
                                     next_cursor=None if last else "next")
            elif query["make"][0] in ("Ford", "Toyota"):
                make = query["make"][0]
                response = _envelope("banktwo", scope=scope, complete=True, items=[
                    {"opaque_ref": "model:sample", "label": "Test model", "year": 2020, "make": make, "model": "Sample"},
                ])
            else:
                return _Response({}, status=404, url=request.full_url)
            return _Response(response, url=request.full_url)

        budget = SelectorJobControl(30, clock=lambda: 0, dispatch_interval=0)
        client = SourceConnectorClient("https://banktwo.test", provider="banktwo", opener=open_request)
        provider = _SourceCatalogProvider(client, deepening_control=budget)
        with patch.object(catalog_service, "_stored_banktwo_make_label", return_value=None):
            first = provider.resolve_catalog(CatalogRequest(2020, "ford", "placeholder", scope="models"))
        self.assertEqual(calls, [("makes", []), ("makes", ["next"]), ("models", ["Ford"])])
        [proof] = [item["metadata"] for item in first["provenance"] if "exact_make_labels" in item["metadata"]]
        self.assertEqual(proof["exact_make_labels"], {"ford": "Ford", "toyota": "Toyota"})
        self.assertEqual(proof["connector_origin"], "https://banktwo.test")
        calls.clear()
        with patch.object(catalog_service, "_stored_banktwo_make_label", return_value=proof["exact_make_labels"]["toyota"]):
            second = provider.resolve_catalog(CatalogRequest(2020, "toyota", "placeholder", scope="models"))
        self.assertEqual(calls, [("models", ["Toyota"])])
        self.assertEqual(second["rows"][0]["make"], "Toyota")

    def test_stored_make_hint_requires_positive_in_scope_models_and_preserves_fallback(self):
        from autodata_ingestion.selector_job import SelectorJobControl

        for response_shape in ("matching", "not_found", "empty", "wrong_year", "wrong_market", "insufficient_time"):
            with self.subTest(response_shape=response_shape):
                now = [0.0]
                calls = []
                proofs = []

                def opener(request, timeout):
                    parsed = urlsplit(request.full_url)
                    scope = parsed.path.rsplit("/", 1)[1]
                    label = parse_qs(parsed.query).get("make", [""])[0]
                    calls.append((now[0], scope, label))
                    if scope == "makes":
                        items = [{"opaque_ref": "make", "label": "Example-Motors", "year": 2020,
                                  "make": "Example-Motors"}]
                    else:
                        items = [{"opaque_ref": "model", "label": "Roadster", "year": 2020,
                                  "make": label, "model": "Roadster", "region": "US"}]
                    if label == "Example Motors":
                        if response_shape == "not_found":
                            return _Response({}, url=request.full_url, status=404)
                        if response_shape == "empty":
                            items = []
                        if response_shape == "wrong_year":
                            items[0]["year"] = 2019
                        if response_shape == "wrong_market":
                            items[0]["region"] = "CA"
                    return _Response(_envelope("banktwo", scope=scope, complete=True, items=items),
                                     url=request.full_url)

                control = SelectorJobControl(20, clock=lambda: now[0],
                                             sleep=lambda seconds: now.__setitem__(0, now[0] + seconds))
                control.before_request()
                if response_shape == "insufficient_time":
                    now[0] = 9
                client = SourceConnectorClient("https://banktwo.test", provider="banktwo", opener=opener)
                page, label = client.catalog_models_with_make_proof(
                    2020, "example-motors", make_hint="Example Motors", read_control=control,
                    on_make_pages=proofs.extend, region="US",
                )
                self.assertEqual(page.body["items"][0]["region"], "US")
                self.assertEqual(page.body["items"][0]["year"], 2020)
                if response_shape == "matching":
                    self.assertEqual(label, "Example Motors")
                    self.assertEqual(calls, [(6, "models", "Example Motors")])
                    self.assertFalse(proofs)
                else:
                    self.assertEqual(label, "Example-Motors")
                    self.assertEqual(calls, [(9, "makes", ""), (15, "models", "Example-Motors")] if
                                     response_shape == "insufficient_time" else [
                                         (6, "models", "Example Motors"), (12, "makes", ""),
                                         (18, "models", "Example-Motors"),
                                     ])
                    self.assertEqual(len(proofs), 1)

    def test_complete_parent_absence_retains_original_paginated_evidence(self):
        calls = []
        payloads = []

        def open_request(request, timeout):
            calls.append(request.full_url)
            parsed = urlsplit(request.full_url)
            if parsed.path.endswith("/models"):
                return _Response({}, status=404, url=request.full_url)
            second = parse_qs(parsed.query).get("cursor") == ["page-2"]
            payload = _envelope(
                "banktwo", scope="makes", complete=second,
                next_cursor=None if second else "page-2",
                request_id="00000000-0000-4000-8000-00000000000" + ("3" if second else "2"),
                source_revision="makes-page-2" if second else "makes-page-1",
                source_locator="source:makes:page-2" if second else "source:makes:page-1",
                items=[{"opaque_ref": "make:toyota", "label": "Toyota", "year": 2027, "make": "Toyota"}],
            )
            payloads.append(json.dumps(payload).encode())
            return _Response(payload, url=request.full_url)

        client = SourceConnectorClient("https://banktwo.test", provider="banktwo", opener=open_request)
        try:
            absence = client.catalog("models", {"year": 2027, "make": "ford"})
        except SourceConnectorError as error:
            self.fail(f"complete parent absence was discarded as {error.code}")
        from autodata_ingestion.source_connector_client import SourceCatalogAbsence
        self.assertIsInstance(absence, SourceCatalogAbsence)
        self.assertEqual(absence.requested_scope, "models")
        self.assertEqual(absence.requested_selector, {"year": 2027, "make": "ford"})
        self.assertEqual(absence.parent_scope, "makes")
        self.assertEqual(absence.parent_selector, {"year": 2027})
        self.assertEqual((absence.missing_field, absence.missing_value), ("make", "ford"))
        self.assertEqual([page.raw_envelope for page in absence.pages], payloads)
        self.assertEqual([page.source_revision for page in absence.pages], ["makes-page-1", "makes-page-2"])
        self.assertEqual(len(calls), 3)
        result = _SourceCatalogProvider(client).resolve_catalog(
            CatalogRequest(2027, "ford", "placeholder", scope="models"),
        )
        self.assertEqual(result["rows"], [])
        self.assertTrue(result["complete"])
        self.assertEqual([item["source_uri"] for item in result["provenance"]],
                         ["source:makes:page-1", "source:makes:page-2"])
        self.assertEqual([item["source_version"] for item in result["provenance"]],
                         ["makes-page-1", "makes-page-2"])
        self.assertEqual([item["metadata"]["request_id"] for item in result["provenance"]], [
            "00000000-0000-4000-8000-000000000002", "00000000-0000-4000-8000-000000000003",
        ])

    def test_merged_models_complete_with_real_parent_absence_provenance(self):
        def open_request(request, timeout):
            parsed = urlsplit(request.full_url)
            if parsed.hostname == "bankone.test":
                return _Response(_envelope(
                    scope="models", complete=True, source_locator="source:bankone:models:2027:ford",
                    items=[{"opaque_ref": "model:focus", "label": "Focus", "year": 2027, "make": "Ford", "model": "Focus"}],
                ), url=request.full_url)
            if parsed.path.endswith("/models"):
                return _Response({}, status=404, url=request.full_url)
            return _Response(_envelope(
                "banktwo", scope="makes", complete=True, source_revision="banktwo-makes-2027",
                request_id="00000000-0000-4000-8000-000000000002",
                source_locator="source:banktwo:makes:2027", items=[],
            ), url=request.full_url)

        providers = [_SourceCatalogProvider(SourceConnectorClient(
            f"https://{provider}.test", provider=provider, opener=open_request,
        )) for provider in ("bankone", "banktwo")]
        result = CacheFirstCatalogService(cache_reader=lambda _: None, providers=providers).resolve(
            CatalogRequest(2027, "ford", "placeholder", scope="models"),
        )
        self.assertTrue(result.complete)
        self.assertEqual(result.missing_scopes, ())
        self.assertEqual([row["model"] for row in result.rows], ["Focus"])
        self.assertEqual(len(result.provenance), 2)
        proof = result.provenance[1]
        self.assertEqual(proof["provider"], "autoapitwo")
        self.assertEqual(proof["source_uri"], "source:banktwo:makes:2027")
        self.assertEqual(proof["source_version"], "banktwo-makes-2027")
        self.assertEqual(proof["metadata"], {
            "request_id": "00000000-0000-4000-8000-000000000002", "wire_provider": "banktwo",
            "coverage_basis": "complete_parent_absence", "requested_scope": "models",
            "requested_selector": {"year": 2027, "make": "ford"},
            "parent_scope": "makes", "parent_selector": {"year": 2027},
            "missing_field": "make", "missing_value": "ford",
        })

    def test_configuration_absence_cannot_hide_other_provider_failure(self):
        def open_request(request, timeout):
            parsed = urlsplit(request.full_url)
            scope = parsed.path.rsplit("/", 1)[1]
            if parsed.hostname == "bankone.test":
                return _Response({}, status=502, url=request.full_url)
            if scope == "configurations":
                return _Response({}, status=404, url=request.full_url)
            items = [{"opaque_ref": "make:honda", "label": "Honda", "year": 2020, "make": "Honda"}] if scope == "makes" else []
            return _Response(_envelope("banktwo", scope=scope, complete=True, items=items,
                source_locator=f"source:banktwo:{scope}:2020:honda"), url=request.full_url)

        providers = [_SourceCatalogProvider(SourceConnectorClient(
            f"https://{provider}.test", provider=provider, opener=open_request,
        )) for provider in ("bankone", "banktwo")]
        written = []
        result = CacheFirstCatalogService(cache_reader=lambda _: None, providers=providers,
            cache_writer=written.append).resolve(CatalogRequest(2020, "Honda", "Accord", scope="configurations"))
        self.assertFalse(result.complete)
        self.assertEqual(result.rows, ())
        self.assertEqual(result.missing_scopes, ("configurations", "provider"))
        self.assertEqual(result.provenance[0]["metadata"]["coverage_basis"], "complete_parent_absence")
        self.assertEqual(written, [result])

    def test_configuration_absence_is_proved_at_make_or_model_parent(self):
        for absent_field in ("make", "model"):
            with self.subTest(absent_field=absent_field):
                def open_request(request, timeout):
                    scope = urlsplit(request.full_url).path.rsplit("/", 1)[1]
                    if scope == "configurations":
                        return _Response({}, status=404, url=request.full_url)
                    items = []
                    if scope == "makes" and absent_field == "model":
                        items = [{"opaque_ref": "make:ford", "label": "Ford", "year": 2027, "make": "Ford"}]
                    return _Response(_envelope(
                        "banktwo", scope=scope, complete=True, items=items,
                        source_locator=f"source:banktwo:{scope}:2027",
                    ), url=request.full_url)
                provider = _SourceCatalogProvider(SourceConnectorClient(
                    "https://banktwo.test", provider="banktwo", opener=open_request,
                ))
                try:
                    result = provider.resolve_catalog(CatalogRequest(2027, "ford", "focus", scope="configurations"))
                except SourceConnectorError as error:
                    self.fail(f"complete parent absence was discarded as {error.code}")
                self.assertEqual(result["rows"], [])
                self.assertTrue(result["complete"])
                self.assertEqual(result["missing_scopes"], [])
                proof = result["provenance"][0]
                self.assertEqual(proof["metadata"]["missing_field"], absent_field)
                self.assertEqual(proof["metadata"]["parent_scope"], "makes" if absent_field == "make" else "models")
                if absent_field == "model":
                    self.assertEqual(proof["metadata"]["parent_selector"], {"year": 2027, "make": "Ford"})

    def test_child_failure_after_parent_match_remains_incomplete(self):
        for make in ("Ford", "ford"):
            with self.subTest(make=make):
                def open_request(request, timeout):
                    if urlsplit(request.full_url).path.endswith("/models"):
                        return _Response({}, status=404, url=request.full_url)
                    return _Response(_envelope("banktwo", scope="makes", complete=True, items=[{
                        "opaque_ref": "make:ford", "label": "Ford", "year": 2027, "make": "Ford",
                    }]), url=request.full_url)
                provider = _SourceCatalogProvider(SourceConnectorClient(
                    "https://banktwo.test", provider="banktwo", opener=open_request,
                ))
                result = CacheFirstCatalogService(cache_reader=lambda _: None, providers=[provider]).resolve(
                    CatalogRequest(2027, make, "placeholder", scope="models"),
                )
                self.assertFalse(result.complete)
                self.assertIn("provider", result.missing_scopes)
                self.assertEqual(result.provenance, ())

    def test_parent_absence_requires_complete_successful_enumeration(self):
        cases = ("missing_field", "missing_cursor", "repeated_cursor", "malformed_cursor", "malformed_body",
                 "401", "403", "404", "429", "503", "timeout")
        for case in cases:
            with self.subTest(case=case):
                def open_request(request, timeout):
                    if urlsplit(request.full_url).path.endswith("/models"):
                        return _Response({}, status=404, url=request.full_url)
                    if case.isdigit():
                        return _Response({}, status=int(case), url=request.full_url)
                    if case == "timeout":
                        raise URLError(TimeoutError())
                    if case == "malformed_body":
                        return _Response(b"{", url=request.full_url)
                    if case == "missing_field":
                        return _Response(_envelope("banktwo", scope="makes", complete=True, items=[{
                            "opaque_ref": "make:ford", "label": "Ford", "year": 2027,
                        }]), url=request.full_url)
                    cursor = {"missing_cursor": None, "repeated_cursor": "same", "malformed_cursor": 123}[case]
                    return _Response(_envelope(
                        "banktwo", scope="makes", complete=False, next_cursor=cursor, items=[],
                    ), url=request.full_url)
                provider = _SourceCatalogProvider(SourceConnectorClient(
                    "https://banktwo.test", provider="banktwo", opener=open_request,
                ))
                result = CacheFirstCatalogService(cache_reader=lambda _: None, providers=[provider]).resolve(
                    CatalogRequest(2027, "ford", "placeholder", scope="models"),
                )
                self.assertFalse(result.complete)
                self.assertIn("provider", result.missing_scopes)
                self.assertEqual(result.provenance, ())

    def test_parent_absence_after_child_page_is_rejected_as_contradictory(self):
        def open_request(request, timeout):
            parsed = urlsplit(request.full_url)
            if parsed.path.endswith("/models"):
                if "cursor" in parse_qs(parsed.query):
                    return _Response({}, status=404, url=request.full_url)
                return _Response(_envelope("banktwo", scope="models", complete=False,
                    next_cursor="page-2", items=[{
                        "opaque_ref": "model:focus", "label": "Focus", "year": 2027,
                        "make": "Ford", "model": "Focus",
                    }]), url=request.full_url)
            return _Response(_envelope("banktwo", scope="makes", complete=True, items=[]), url=request.full_url)
        provider = _SourceCatalogProvider(SourceConnectorClient(
            "https://banktwo.test", provider="banktwo", opener=open_request,
        ))
        with self.assertRaisesRegex(ValueError, "contradicted prior child pages"):
            provider.resolve_catalog(CatalogRequest(2027, "ford", "placeholder", scope="models"))

    def test_banktwo_label_lookup_requires_complete_advancing_pages(self):
        calls = []
        def open_request(request, timeout):
            calls.append(request.full_url)
            if "/makes?" not in request.full_url:
                return _Response({}, status=404, url=request.full_url)
            return _Response(_envelope("banktwo", scope="makes", complete=False, next_cursor="same", items=[{
                "opaque_ref": "make:ford", "label": "Ford", "year": 2020, "make": "Ford",
            }]), url=request.full_url)

        client = SourceConnectorClient("https://banktwo.test", provider="banktwo", opener=open_request)
        with self.assertRaises(SourceConnectorError) as caught:
            client.catalog("models", {"year": 2020, "make": "ford"})
        self.assertEqual(caught.exception.code, "INVALID_UPSTREAM_RESPONSE")
        self.assertEqual(len(calls), 3)

    def test_banktwo_label_lookup_walks_all_pages_before_accepting_match(self):
        calls = []
        def open_request(request, timeout):
            parsed = urlsplit(request.full_url)
            query = parse_qs(parsed.query)
            calls.append(request.full_url)
            if parsed.path.endswith("/models"):
                if query.get("make") != ["Ford"]:
                    return _Response({}, status=404, url=request.full_url)
                return _Response(_envelope("banktwo", scope="models", complete=True, items=[]), url=request.full_url)
            second = query.get("cursor") == ["page-2"]
            items = [{"opaque_ref": "make:ford", "label": "Ford", "year": 2020, "make": "Ford"}] if second else []
            return _Response(_envelope("banktwo", scope="makes", complete=second, next_cursor=None if second else "page-2", items=items), url=request.full_url)

        client = SourceConnectorClient("https://banktwo.test", provider="banktwo", opener=open_request)
        self.assertTrue(client.catalog("models", {"year": 2020, "make": "ford"}).complete)
        self.assertEqual(len(calls), 4)
        self.assertIn("cursor=page-2", calls[2])

    def test_banktwo_label_lookup_does_not_reset_callers_deadline(self):
        clock = [10.0]
        calls = []
        def open_request(request, timeout):
            calls.append(request.full_url)
            clock[0] += 2
            return _Response({}, status=404, url=request.full_url)

        client = SourceConnectorClient("https://banktwo.test", provider="banktwo", opener=open_request)
        with patch("autodata_ingestion.source_connector_client.time.monotonic", side_effect=lambda: clock[0]):
            with self.assertRaises(SourceConnectorError) as caught:
                client.catalog("models", {"year": 2020, "make": "ford"}, timeout=1)
        self.assertEqual(caught.exception.code, "UPSTREAM_UNAVAILABLE")
        self.assertEqual(len(calls), 1)

    def test_banktwo_label_lookup_accounts_for_every_background_source_read(self):
        from types import SimpleNamespace
        dispatched = []
        controls = []
        def before_request():
            controls.append(len(dispatched))
            return 5
        def open_request(request, timeout):
            dispatched.append(request.full_url)
            scope = urlsplit(request.full_url).path.rsplit("/", 1)[1]
            if scope == "models" and parse_qs(urlsplit(request.full_url).query).get("make") != ["Ford"]:
                return _Response({}, status=404, url=request.full_url)
            items = [{"opaque_ref": "make:ford", "label": "Ford", "year": 2020, "make": "Ford"}] if scope == "makes" else []
            return _Response(_envelope("banktwo", scope=scope, complete=True, items=items), url=request.full_url)

        client = SourceConnectorClient("https://banktwo.test", provider="banktwo", opener=open_request)
        provider = _SourceCatalogProvider(client, deepening_control=SimpleNamespace(before_request=before_request, remaining=lambda: 5))
        self.assertTrue(provider.resolve_catalog(CatalogRequest(2020, "ford", "placeholder", scope="models"))["complete"])
        self.assertEqual(controls, [0, 1, 2])

    def test_banktwo_label_lookup_preserves_unrelated_provider_errors(self):
        for provider, status in (("banktwo", 429), ("banktwo", 503), ("bankone", 404)):
            with self.subTest(provider=provider, status=status):
                calls = []
                def open_request(request, timeout):
                    calls.append(request.full_url)
                    return _Response({}, status=status, url=request.full_url)
                client = SourceConnectorClient(f"https://{provider}.test", provider=provider, opener=open_request)
                with self.assertRaises(SourceConnectorError) as caught:
                    client.catalog("models", {"year": 2020, "make": "ford"})
                self.assertEqual(caught.exception.status, status)
                self.assertEqual(len(calls), 1)

    def test_year_warmup_rejects_repeated_cursor(self):
        page = _envelope("banktwo", scope="years", complete=False, next_cursor="same", items=[{
            "opaque_ref": "2020", "label": "2020", "year": 2020,
        }])
        client = SourceConnectorClient(
            "https://banktwo.cars.tk", provider="banktwo",
            opener=lambda request, timeout: _Response(page, url=request.full_url),
        )
        with self.assertRaisesRegex(ValueError, "pagination did not advance"):
            _read_year_pages(client)

    def test_sparse_selector_scopes_keep_completeness_and_years_are_unfiltered(self):
        cases = (
            ("years", {"opaque_ref": "year:2020", "label": "2020", "year": 2020}, {"year"}),
            ("makes", {"opaque_ref": "make:example", "label": "Example", "year": 2020, "make": "Example"}, {"year", "make"}),
            ("models", {"opaque_ref": "model:sedan", "label": "Sedan", "year": 2020, "make": "Example", "model": "Sedan"}, {"year", "make", "model"}),
        )
        for scope, item, expected_fields in cases:
            with self.subTest(scope=scope):
                calls = []

                def open_request(request, timeout):
                    calls.append(request.full_url)
                    return _Response(_envelope("banktwo", scope=scope, complete=True, items=[item]), url=request.full_url)

                provider = _SourceCatalogProvider(SourceConnectorClient(
                    "https://banktwo.cars.tk", provider="banktwo", opener=open_request,
                ))
                request = CatalogRequest(2020, "placeholder", "placeholder", scope=scope)
                self.assertTrue(provider.resolve_catalog(request)["complete"])
                result = CacheFirstCatalogService(cache_reader=lambda _request: None, providers=[provider]).resolve(request)

                self.assertTrue(result.complete)
                self.assertEqual(len(result.rows), 1)
                self.assertTrue(expected_fields.issubset(result.rows[0]))
                self.assertFalse({"year", "make", "model", "region"}.issubset(result.rows[0]))
                persistence = _persist_resolved_catalog_rows(result.rows, scope=scope, provenance=result.provenance)
                self.assertEqual(persistence["status"], "no_persistable_rows")
                if scope == "years":
                    self.assertNotIn("year=", calls[0])

    def test_same_canonical_row_retains_both_provider_mappings(self):
        canonical = {"year": 2020, "make": "Example", "model": "Sedan", "region": "US"}
        merged = _merge_rows([], [
            {**canonical, "provider_mappings": [{"provider": "autoapi", "entity_type": "car", "provider_id": "one:1"}]},
            {**canonical, "provider_mappings": [{"provider": "autoapitwo", "entity_type": "car", "provider_id": "two:1"}]},
        ])
        self.assertEqual(len(merged), 1)
        self.assertEqual(
            {(mapping["provider"], mapping["provider_id"]) for mapping in merged[0]["provider_mappings"]},
            {("autoapi", "one:1"), ("autoapitwo", "two:1")},
        )

    def test_catalog_sync_keeps_structured_dimensions_and_opaque_ref(self):
        source_ref = "hmac:v1:opaque-vehicle"
        page = _envelope("banktwo", scope="configurations", complete=True, source_locator="source:catalog:123", items=[{
            "opaque_ref": source_ref, "label": "Example Sedan 2.4L AWD",
            "year": 2020, "make": "Example", "model": "Sedan",
            "configuration": "Touring", "engine": "2.4L",
            "drivetrain": "AWD", "region": "CA",
        }])
        client = SourceConnectorClient(
            "https://banktwo.cars.tk", provider="banktwo",
            opener=lambda request, timeout: _Response(page, url=request.full_url),
        )
        row, = list(_iter_catalog_rows(client))
        self.assertEqual((row["engine"], row["drivetrain"], row["region"]), ("2.4L", "AWD", "CA"))
        self.assertEqual(row["source_vehicle_ref"], source_ref)
        self.assertEqual(row["provider_mappings"][0]["provider_id"], source_ref)
        self.assertNotIn("autoapitwo_vehicle_id", row)

    def test_catalog_sync_uses_each_v1_page_revision_for_snapshot_watermark(self):
        pages = iter((
            _envelope("banktwo", scope="configurations", complete=False, next_cursor="page-2",
                      source_revision="bank-rev-1", source_locator="source:page:1", items=[{
                          "opaque_ref": "car:1", "label": "Example Sedan", "year": 2020,
                          "make": "Example", "model": "Sedan",
                      }]),
            _envelope("banktwo", scope="configurations", complete=True,
                      source_revision="bank-rev-2", source_locator="source:page:2", items=[{
                          "opaque_ref": "car:2", "label": "Example Coupe", "year": 2021,
                          "make": "Example", "model": "Coupe",
                      }]),
        ))

        class Client:
            base_url = "https://banktwo.cars.tk"

            def catalog(self, scope, selector=None, cursor=None):
                return SourceConnectorClient(
                    self.base_url, provider="banktwo",
                    opener=lambda request, timeout: _Response(next(pages), url=request.full_url),
                ).catalog(scope, selector, cursor)

        persisted = []
        with patch("autodata_ingestion.catalog_sync.source_connector_registry", return_value={"banktwo": Client()}), \
                patch.object(catalog_sync, "_persist_batch", side_effect=lambda *args: persisted.append(args)), \
                patch.object(catalog_sync, "_finish"):
            catalog_sync._run_claimed("sync-v1", "legacy-job-version", "legacy-traversal")

        self.assertEqual([entry[2] for entry in persisted], ["bank-rev-1", "bank-rev-2"])
        self.assertEqual([entry[3] for entry in persisted], ["source:page:1", "source:page:2"])

    def test_persist_batch_uses_row_revision_but_keeps_legacy_fallback(self):
        from autodata_ingestion import vehicle_selection_persistence

        with patch.object(vehicle_selection_persistence, "persist_vehicle_selection_list") as persist, \
                patch.object(catalog_sync, "_record_scopes"):
            catalog_sync._persist_batch("sync-1", [{"year": 2020, "source_revision": "bank-rev", "source_locator": "source:page"}], "legacy-job", "legacy-uri")
        self.assertEqual(persist.call_args.kwargs["source_version"], "bank-rev")
        self.assertEqual(persist.call_args.kwargs["source_uri"], "source:page")

        with patch.object(vehicle_selection_persistence, "persist_vehicle_selection_list") as persist, \
                patch.object(catalog_sync, "_record_scopes"):
            catalog_sync._persist_batch("sync-1", [{"year": 2020}], "legacy-job", "legacy-uri")
        self.assertEqual(persist.call_args.kwargs["source_version"], "legacy-job")
        self.assertEqual(persist.call_args.kwargs["source_uri"], "legacy-uri")

    def test_unconfigured_catalog_jobs_use_banktwo_v1_default(self):
        banktwo = type("Client", (), {"base_url": "https://banktwo.cars.tk"})()
        with patch.dict(os.environ, {}, clear=True), \
                patch("autodata_ingestion.catalog_years.source_connector_registry", return_value={"banktwo": banktwo}) as registry, \
                patch.object(catalog_years, "_read_year_pages", return_value=([2020], "https://banktwo.cars.tk/v1/catalog/years")), \
                patch.object(catalog_years, "persist_catalog_years", return_value={"year_count": 1}) as persist_years, \
                patch.object(catalog_years, "_finish") as finish_years:
            catalog_years._run_claimed("sync-1", "legacy-version")
            registry.assert_called_once_with(include_defaults=True)
            self.assertEqual(persist_years.call_args.kwargs["source_uri"], "https://banktwo.cars.tk/v1/catalog/years")
            self.assertEqual(finish_years.call_args.kwargs["status"], "completed")

        with patch.dict(os.environ, {}, clear=True), \
                patch("autodata_ingestion.catalog_sync.source_connector_registry", return_value={"banktwo": banktwo}) as registry, \
                patch("autodata_ingestion.catalog_sync._iter_catalog_rows", return_value=[{"year": 2020, "make": "Example", "model": "Sedan"}]), \
                patch.object(catalog_sync, "_persist_batch") as persist_rows, \
                patch.object(catalog_sync, "_finish") as finish_rows:
            catalog_sync._run_claimed("sync-2", "legacy-version", "legacy-traversal")
            registry.assert_called_once_with(include_defaults=True)
            self.assertEqual(persist_rows.call_args.args[3], "https://banktwo.cars.tk/v1/catalog/configurations")
            self.assertEqual(finish_rows.call_args.kwargs["status"], "completed")


if __name__ == "__main__":
    unittest.main()


def test_retry_after_is_redacted_and_available_to_durable_scheduler():
    import pytest
    from urllib.error import HTTPError
    def opener(request, timeout):
        raise HTTPError(request.full_url,429,'limited',{'Retry-After':'120'},None)
    client=SourceConnectorClient('https://bankone.cars.tk',provider='bankone',opener=opener)
    with pytest.raises(SourceConnectorError) as caught:
        client.read_resource('opaque')
    assert caught.value.retry_after_seconds==120
