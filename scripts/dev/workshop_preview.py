#!/usr/bin/env python3
"""Serve the checked-out Workshop UI on loopback against the public VPS API."""

import argparse
import http.client
import mimetypes
import shutil
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from urllib.parse import urlsplit

ASSETS = Path(__file__).resolve().parents[2] / "apps/api-go/workshop"
PUBLIC_HOST = "autodata.cars.tk"
PUBLIC_PATHS = {
    "/auth/config", "/auth/session", "/workshop/demo-mode.json",
    "/workshop/purchase-config.json", "/v1/workshop/quote",
}
RESPONSE_HEADERS = {
    "content-type", "content-length", "content-security-policy", "retry-after",
    "preference-applied", "workshop-article-view", "server-timing", "link",
    "x-content-type-options", "workshop-index-wait",
}


class Preview(BaseHTTPRequestHandler):
    def log_request(self, code="-", size="-"):
        # Keep article and media identifiers out of the development log.
        if int(code) >= 400 and code != 401:
            self.log_message("GET returned %s", code)

    def do_GET(self):
        port = self.server.server_port
        if self.headers.get("Host") not in (f"localhost:{port}", f"127.0.0.1:{port}"):
            return self.send_error(400)
        url = urlsplit(self.path)
        if url.scheme or url.netloc:
            return self.send_error(400)
        if url.path in ("/", "/workshop", "/workshop/"):
            return self.asset(ASSETS / "index.html")
        if url.path in PUBLIC_PATHS or url.path.startswith("/v1/catalog/"):
            return self.public_read()
        if url.path.startswith("/workshop/"):
            path = (ASSETS / url.path.removeprefix("/workshop/")).resolve()
            if path.is_relative_to(ASSETS) and path.is_file():
                return self.asset(path)
        self.send_error(404)

    def asset(self, path):
        body = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", mimetypes.guess_type(path)[0] or "application/octet-stream")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def public_read(self):
        # Only forward content negotiation. Sessions and writes belong on the live site.
        headers = {key: self.headers[key] for key in ("Accept", "Prefer") if key in self.headers}
        conn = http.client.HTTPSConnection(PUBLIC_HOST, timeout=20)
        self.close_connection = True
        try:
            conn.request("GET", self.path, headers=headers)
            response = conn.getresponse()
            self.send_response(response.status)
            self.send_header("Cache-Control", "no-store")
            for name, value in response.getheaders():
                if name.lower() in RESPONSE_HEADERS:
                    self.send_header(name, value)
            self.end_headers()
            try:
                shutil.copyfileobj(response, self.wfile)
            except (OSError, http.client.HTTPException):
                # A cancelled read or incomplete body ends this response.
                return
        except (OSError, http.client.HTTPException):
            self.send_error(502, "Workshop API unavailable")
        finally:
            conn.close()


def check_workshop(url):
    """Exercise the public reader with the real selector, index, search and media."""
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        page.set_default_timeout(20000)
        page.goto(url)
        expect(page.locator("#public-manuals a").first).to_be_visible(timeout=15000)
        for name, value in (("year", "2015"), ("make", "gmc"), ("model", "terrain")):
            page.select_option("#" + name, value)
        page.select_option("#configuration", label="Base configuration")
        page.locator("#selected-preview").click()
        page.locator("#search").fill("brake pads")
        page.locator("#articles a").filter(has_text="Brake Pads").first.click()
        expect(page.locator("#article-title")).to_contain_text("Brake Pads", timeout=15000)
        page.locator("#article-content img").first.evaluate("img => img.decode()")
        page.reload()
        expect(page.locator("#article-title")).to_contain_text("Brake Pads", timeout=15000)
        page.locator("#back").click()
        expect(page.locator("#search")).to_have_value("brake pads", timeout=15000)
        expect(page.locator("#articles a").first).to_be_visible(timeout=15000)
        browser.close()
    print("PASS  Vehicle selection, public index, search, article, diagram, reload and return")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=18081)
    parser.add_argument("--check", action="store_true", help="Run Chromium against the checkout and exit")
    args = parser.parse_args()
    port = 0 if args.check else args.port
    with ThreadingHTTPServer(("127.0.0.1", port), Preview) as server:
        url = f"http://127.0.0.1:{server.server_port}/workshop"
        if args.check:
            Thread(target=server.serve_forever, daemon=True).start()
            try:
                check_workshop(url)
            finally:
                server.shutdown()
        else:
            print(f"Read-only Workshop preview at {url}", flush=True)
            server.serve_forever()
