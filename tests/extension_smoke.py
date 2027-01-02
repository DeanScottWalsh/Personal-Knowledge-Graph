r"""Live Edge/Chrome/Firefox smoke test for the account-import extension.

Run manually from the repository root, for example::

    venv\Scripts\python.exe tests\extension_smoke.py --browser edge
    venv\Scripts\python.exe tests\extension_smoke.py --browser chrome --executable C:\path\chrome.exe
    venv\Scripts\python.exe tests\extension_smoke.py --browser firefox

The script starts a temporary Phase 3 app bridge and harmless fixture HTTP servers
(the runner test pages and synthetic Netflix/Amazon-structure pages), launches the
browser with a temporary profile and the extension, pairs through the popup, and runs
the runner test flow plus the Netflix, Amazon orders, Prime Video and Amazon lists
fixture flows against the same production logic.

It requires only the standard library and an installed browser. Edge/Chrome use the
DevTools protocol; Firefox uses its built-in Marionette server (no geckodriver needed)
to install the unpacked extension as a temporary add-on. Microsoft Edge still honours
--load-extension. Stock Google Chrome 137+ ignores that flag; the script uses Chrome's
DevTools Extensions.loadUnpacked command for Chrome.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import account_bridge  # noqa: E402

EXTENSION_DIR = ROOT / "extension"
EXTENSION_ID = "oidmgmahfkekmldjfhlffghhdeedkobm"
FIREFOX_EXTENSION_ID = "account-importer@graph-knowledge.local"
FIREFOX_EXTENSION_UUID = "11111111-2222-4333-8444-555555555555"
FIXTURE_DIR = ROOT / "tests" / "fixtures" / "extension_fixture"
NETFLIX_FIXTURE_DIR = ROOT / "tests" / "fixtures" / "netflix_fixture"
AMAZON_FIXTURE_DIR = ROOT / "tests" / "fixtures" / "amazon_fixture"
PRIME_FIXTURE_DIR = ROOT / "tests" / "fixtures" / "prime_fixture"
AMAZON_FIXTURE_PRODUCT_CATEGORIES = {
    "B000000001": ["Grocery", "Drinks", "Hot Chocolate & Malted Drinks", "Cocoa"],
    "B000000002": ["Electronics & Photo", "Headphones", "Audio & HiFi"],
    "B000000003": ["Clothing", "Men's Clothing", "Tops & Tees"],
    "B000000004": ["Home & Kitchen", "Bedding", "Bed Sheets"],
    "B000000005": [
        "Books", "University Textbooks", "Medicine & Health Sciences",
        "Medicine", "Basic Sciences", "Neuroscience",
    ],
}
NETFLIX_FIXTURE_ROUTES = {
    "/browse": "browse.html",
    "/account/profiles": "account_profiles.html",
    "/settings/token-synthetic": "settings.html",
    "/settings/viewed/token-synthetic": "viewed.html",
    "/settings/rated/token-synthetic": "rated.html",
}
NETFLIX_FIXTURE_GENRES = {
    "81000001": ["Comedies", "Action & Adventure Movies"],
    "81000002": ["Sitcoms", "Sci-Fi Series", "Comedy Series", "Action & Adventure Series"],
    "81000003": ["Documentaries"],
    "81000004": ["Dramas"],
    "81000005": ["Sitcoms", "Sci-Fi Series"],
    "81000006": ["Documentaries"],
    "81000007": ["Thrillers", "Mysteries"],
}
NO_PROXY = urllib.request.ProxyHandler({})


class SmokeFailure(AssertionError):
    pass


def check(condition, message):
    if not condition:
        raise SmokeFailure(message)


# ---------------------------------------------------------------------------
# Minimal RFC 6455 WebSocket client for talking to the Chromium DevTools protocol


class WebSocketConnection:
    def __init__(self, url, timeout=20):
        parts = urlsplit(url)
        host = parts.hostname
        port = parts.port or (443 if parts.scheme == "wss" else 80)
        self.sock = socket.create_connection((host, port), timeout=timeout)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        path = parts.path or "/"
        if parts.query:
            path += "?" + parts.query
        request = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self.sock.sendall(request.encode("ascii"))
        header = b""
        while b"\r\n\r\n" not in header:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise SmokeFailure("DevTools WebSocket handshake closed.")
            header += chunk
        head, rest = header.split(b"\r\n\r\n", 1)
        if b" 101 " not in head.split(b"\r\n", 1)[0]:
            raise SmokeFailure(f"DevTools WebSocket handshake failed: {head[:200]!r}")
        self.buffer = bytearray(rest)
        self.fragments = []
        self.fragment_opcode = None

    def _read_exact(self, count):
        while len(self.buffer) < count:
            chunk = self.sock.recv(max(4096, count - len(self.buffer)))
            if not chunk:
                raise SmokeFailure("DevTools WebSocket closed.")
            self.buffer.extend(chunk)
        data = bytes(self.buffer[:count])
        del self.buffer[:count]
        return data

    def _send_frame(self, opcode, payload=b""):
        header = bytearray([0x80 | opcode])
        length = len(payload)
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header += struct.pack("!H", length)
        else:
            header.append(0x80 | 127)
            header += struct.pack("!Q", length)
        mask = os.urandom(4)
        header += mask
        masked = bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))
        self.sock.sendall(bytes(header) + masked)

    def send_text(self, text):
        self._send_frame(0x1, text.encode("utf-8"))

    def recv_message(self):
        while True:
            first, second = self._read_exact(2)
            final = bool(first & 0x80)
            opcode = first & 0x0F
            masked = bool(second & 0x80)
            length = second & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._read_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._read_exact(8))[0]
            mask = self._read_exact(4) if masked else None
            payload = self._read_exact(length)
            if mask:
                payload = bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))
            if opcode == 0x9:  # ping
                self._send_frame(0xA, payload)
                continue
            if opcode == 0xA:
                continue
            if opcode == 0x8:
                raise SmokeFailure("DevTools WebSocket closed by browser.")
            if opcode in (0x1, 0x2):
                if final:
                    return payload.decode("utf-8") if opcode == 0x1 else payload
                self.fragments = [payload]
                self.fragment_opcode = opcode
                continue
            if opcode == 0x0 and self.fragments:
                self.fragments.append(payload)
                if final:
                    data = b"".join(self.fragments)
                    self.fragments = []
                    fragment_opcode = self.fragment_opcode
                    self.fragment_opcode = None
                    return data.decode("utf-8") if fragment_opcode == 0x1 else data

    def close(self):
        try:
            self._send_frame(0x8)
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass


class CDPPage:
    def __init__(self, websocket_url, label="page"):
        self.label = label
        self.ws = WebSocketConnection(websocket_url)
        self.next_id = 1

    def call(self, method, params=None, timeout=20):
        self.ws.sock.settimeout(timeout)
        request_id = self.next_id
        self.next_id += 1
        self.ws.send_text(json.dumps({"id": request_id, "method": method, "params": params or {}}))
        deadline = time.time() + timeout
        while time.time() < deadline:
            message = json.loads(self.ws.recv_message())
            if message.get("id") == request_id:
                if "error" in message:
                    raise SmokeFailure(f"{method} failed: {message['error']}")
                return message.get("result", {})
        raise SmokeFailure(f"Timed out calling {method}.")

    def eval(self, expression, await_promise=True, timeout=20):
        result = self.call(
            "Runtime.evaluate",
            {"expression": expression, "awaitPromise": await_promise, "returnByValue": True},
            timeout=timeout,
        )
        if result.get("exceptionDetails"):
            details = result["exceptionDetails"]
            text = details.get("exception", {}).get("description") or details.get("text") or "JS exception"
            raise SmokeFailure(f"JS exception: {text}")
        return result.get("result", {}).get("value")

    def wait(self, expression, timeout=15, description="condition", interval=0.1):
        deadline = time.time() + timeout
        last_error = None
        while time.time() < deadline:
            try:
                value = self.eval(expression, timeout=max(1, min(5, deadline - time.time())))
                if value:
                    return value
            except Exception as error:  # execution context can vanish during navigation
                last_error = error
            time.sleep(interval)
        raise SmokeFailure(f"Timed out waiting for {description}. Last: {last_error}")

    def navigate(self, url):
        self.call("Page.enable")
        self.call("Runtime.enable")
        self.call("Page.navigate", {"url": url})
        # Page.navigate returns before the new document commits. Waiting only for
        # readyState would match the old extension page, so require the new URL.
        self.wait(
            f"location.href === {json.dumps(url)} && document.readyState === 'complete'",
            timeout=15,
            description=f"navigation to {url}",
        )

    def close(self):
        self.ws.close()


class MarionetteClient:
    """Minimal Marionette JSON-over-TCP client for driving Firefox headless."""

    def __init__(self, port, timeout=20):
        deadline = time.time() + timeout
        last_error = None
        sock = None
        while time.time() < deadline:
            try:
                sock = socket.create_connection(("127.0.0.1", port), timeout=1)
                break
            except OSError as error:
                last_error = error
                time.sleep(0.2)
        if sock is None:
            raise SmokeFailure(f"Firefox Marionette did not start: {last_error}")
        self.sock = sock
        self.sock.settimeout(30)
        self.buffer = bytearray()
        self.next_id = 0
        try:
            greeting = self._read_packet()
        except OSError as error:
            self.close()
            raise SmokeFailure(f"Could not read the Marionette greeting: {error}") from error
        if not isinstance(greeting, dict) or greeting.get("applicationType") != "gecko":
            self.close()
            raise SmokeFailure(f"Unexpected Marionette greeting: {greeting!r}")

    def _read_packet(self):
        while b":" not in self.buffer:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise SmokeFailure("Firefox Marionette connection closed.")
            self.buffer.extend(chunk)
        colon = self.buffer.index(b":")
        length = int(bytes(self.buffer[:colon]))
        while len(self.buffer) < colon + 1 + length:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise SmokeFailure("Firefox Marionette connection closed.")
            self.buffer.extend(chunk)
        payload = bytes(self.buffer[colon + 1:colon + 1 + length])
        del self.buffer[:colon + 1 + length]
        return json.loads(payload.decode("utf-8"))

    def call(self, method, params=None):
        self.next_id += 1
        request_id = self.next_id
        payload = json.dumps([0, request_id, method, params or {}]).encode("utf-8")
        try:
            self.sock.sendall(str(len(payload)).encode("ascii") + b":" + payload)
            while True:
                message = self._read_packet()
                if not isinstance(message, list) or len(message) != 4:
                    continue
                if message[1] != request_id:
                    continue
                _, _, error, result = message
                if error:
                    raise SmokeFailure(
                        f"{method} failed: {error.get('error')}: {error.get('message')}"
                    )
                if isinstance(result, dict) and set(result) == {"value"}:
                    return result["value"]
                return result
        except socket.timeout as error:
            raise SmokeFailure(f"Timed out calling {method}.") from error

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


def _marionette_expression_script(expression):
    text = expression.strip()
    if text.endswith("; true"):
        inner = text[:-len("; true")].strip() + "; return true;"
    else:
        inner = f"return ({text});"
    return f"return (async () => {{ {inner} }})();"


class MarionettePage:
    """Firefox page adapter exposing the small eval/wait/navigate/close API."""

    def __init__(self, browser, handle, label="page"):
        self.browser = browser
        self.handle = handle
        self.label = label

    def eval(self, expression, await_promise=True, timeout=20):
        return self.browser._with_handle(self.handle, "WebDriver:ExecuteScript", {
            "script": _marionette_expression_script(expression),
            "args": [],
            "newSandbox": True,
        })

    def wait(self, expression, timeout=15, description="condition", interval=0.1):
        deadline = time.time() + timeout
        last_error = None
        while time.time() < deadline:
            try:
                value = self.eval(expression)
                if value:
                    return value
            except Exception as error:  # navigation can briefly invalidate the page
                last_error = error
            time.sleep(interval)
        raise SmokeFailure(f"Timed out waiting for {description}. Last: {last_error}")

    def navigate(self, url):
        self.browser._with_handle(self.handle, "WebDriver:Navigate", {"url": url})
        self.wait(
            f"location.href === {json.dumps(url)} && document.readyState === 'complete'",
            timeout=15,
            description=f"navigation to {url}",
        )

    def close(self):
        # Marionette page objects share the browser connection; closing the
        # adapter leaves the tab and connection alone.
        return


class MarionetteBrowser:
    """Marionette-backed browser adapter with CDP-like target discovery."""

    def __init__(self, client, extension_uuid):
        self.client = client
        self.extension_uuid = extension_uuid
        self.extension_base = f"moz-extension://{extension_uuid}"

    def _switch(self, handle):
        self.client.call("WebDriver:SwitchToWindow", {"handle": handle})

    def _current_handle(self):
        try:
            result = self.client.call("WebDriver:GetWindowHandle")
            return result if isinstance(result, str) and result else None
        except SmokeFailure:
            return None

    def _with_handle(self, handle, method, params=None):
        """Run one command on a tab without changing the user-active tab."""
        previous = self._current_handle()
        switched = False
        if previous != handle:
            self._switch(handle)
            switched = True
        try:
            return self.client.call(method, params or {})
        finally:
            if switched and previous:
                try:
                    self._switch(previous)
                except SmokeFailure:
                    pass

    def _handles(self):
        result = self.client.call("WebDriver:GetWindowHandles")
        return list(result) if isinstance(result, list) else []

    def _scan_pages(self):
        pages = []
        previous = self._current_handle()
        try:
            for handle in self._handles():
                try:
                    self._switch(handle)
                    url = str(self.client.call("WebDriver:GetCurrentURL") or "")
                except SmokeFailure:
                    continue
                pages.append({"handle": handle, "url": url, "type": "page"})
        finally:
            if previous:
                try:
                    self._switch(previous)
                except SmokeFailure:
                    pass
        return pages

    def close_page(self, page):
        handle = page.get("handle") if isinstance(page, dict) else getattr(page, "handle", None)
        if not handle:
            return
        previous = self._current_handle()
        try:
            self._switch(handle)
            self.client.call("WebDriver:CloseWindow")
        except SmokeFailure:
            return
        if previous and previous != handle:
            try:
                self._switch(previous)
            except SmokeFailure:
                pass

    def find_page(self, url_part, timeout=10, absent=False):
        deadline = time.time() + timeout
        while True:
            matching = [page for page in self._scan_pages() if url_part in page.get("url", "")]
            if absent:
                if not matching:
                    return None
                if time.time() >= deadline:
                    raise SmokeFailure(f"A page containing {url_part!r} is still open.")
            else:
                if matching:
                    return matching[0]
                if time.time() >= deadline:
                    raise SmokeFailure(f"No page target containing {url_part!r} appeared.")
            time.sleep(0.1)

    def page_from_target(self, target, label="page"):
        return MarionettePage(self, target["handle"], label=label)

    def page_for_url(self, url_part, label="page", timeout=10):
        return self.page_from_target(self.find_page(url_part, timeout=timeout), label=label)

    def open_page(self, url_part):
        page = self.page_for_url(url_part, label=url_part, timeout=10)
        page.wait("document.readyState === 'complete'", description=f"{url_part} ready")
        return page

    def close(self):
        self.client.close()


class CDPBrowser:
    """Thin adapter preserving the chromium CDP harness behind the same interface."""

    def __init__(self, port, extension_id):
        self.port = port
        self.extension_base = f"chrome-extension://{extension_id}"

    def close_page(self, page):
        return

    def find_page(self, url_part, timeout=10, absent=False):
        return find_page_target(self.port, url_part, timeout=timeout, absent=absent)

    def page_from_target(self, target, label="page"):
        return CDPPage(target["webSocketDebuggerUrl"], label=label)

    def page_for_url(self, url_part, label="page", timeout=10):
        return self.page_from_target(self.find_page(url_part, timeout=timeout), label=label)

    def open_page(self, url_part):
        page = self.page_for_url(url_part, label=url_part, timeout=10)
        page.wait("document.readyState === 'complete'", description=f"{url_part} ready")
        return page

    def close(self):
        return


# ---------------------------------------------------------------------------
# Fixture server and helpers


class FixtureHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        path = unquote(urlsplit(self.path).path)
        prefix = "/fixture/"
        if path == prefix + "redirect-outside.html":
            self.send_response(302)
            self.send_header("Location", "/outside.html")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if path == "/outside.html":
            relative = "outside.html"
        elif path.startswith(prefix):
            relative = path[len(prefix):]
        else:
            self.send_error(404)
            return
        target = (FIXTURE_DIR / relative).resolve()
        try:
            target.relative_to(FIXTURE_DIR.resolve())
        except ValueError:
            self.send_error(404)
            return
        if not target.is_file():
            self.send_error(404)
            return
        body = target.read_bytes()
        content_type = "text/html; charset=utf-8" if target.suffix == ".html" else "application/octet-stream"
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):  # noqa: A002
        return


class FixtureServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        # Browsers routinely reset idle keep-alive connections while navigating.
        return


def start_fixture_server():
    server = FixtureServer(("127.0.0.1", 0), FixtureHandler)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{server.server_address[1]}/fixture"


class NetflixFixtureHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        path = unquote(urlsplit(self.path).path)
        relative = NETFLIX_FIXTURE_ROUTES.get(path)
        if relative is not None:
            body = (NETFLIX_FIXTURE_DIR / relative).read_bytes()
        elif path.startswith("/title/"):
            title_id = path[len("/title/"):].strip("/")
            genres = NETFLIX_FIXTURE_GENRES.get(title_id)
            if genres is None:
                self.send_error(404)
                return
            links = " ".join(
                f'<span data-uia="tag-item"><a href="/browse/genre/{index + 1}">{genre},</a></span>'
                for index, genre in enumerate(genres)
            )
            body = (
                "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
                "<title>Netflix fixture — title</title></head><body><main>"
                "<h1>Synthetic title fixture</h1>"
                "<div data-uia='previewModal--tags-genre'><span>Genres:</span> "
                f"{links}</div></main></body></html>"
            ).encode("utf-8")
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):  # noqa: A002
        return


def start_netflix_fixture_server():
    server = FixtureServer(("127.0.0.1", 0), NetflixFixtureHandler)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


class AmazonFixtureHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        parts = urlsplit(self.path)
        path = unquote(parts.path)
        query = parse_qs(parts.query)
        body = None
        if path == "/gp/video/settings/watch-history":
            body = (PRIME_FIXTURE_DIR / "prime_history.html").read_bytes()
        elif path.startswith("/dp/"):
            asin = path[len("/dp/"):].strip("/")
            categories = AMAZON_FIXTURE_PRODUCT_CATEGORIES.get(asin)
            if categories is None:
                self.send_error(404)
                return
            crumbs = "".join(
                f'<li><a class="a-link-normal" href="/b/fixture-{index}">{name}</a></li>'
                for index, name in enumerate(categories)
            )
            body = (
                "<!doctype html><html lang='en-GB'><head><meta charset='utf-8'>"
                "<title>Amazon.co.uk - synthetic product</title></head><body>"
                "<div id='dp-container'><div id='centerCol'>"
                "<span id='productTitle'>Synthetic Product Fixture</span>"
                "<div id='wayfinding-breadcrumbs_feature_div'><ul class='a-unordered-list'>"
                f"{crumbs}</ul></div></div></div></body></html>"
            ).encode("utf-8")
        else:
            relative = None
            if path == "/hz/wishlist/ls":
                relative = "lists_hub.html"
            elif path == "/hz/wishlist/ls/EXAMPLELIST1":
                relative = "wishlist_main.html"
            elif path == "/hz/wishlist/ls/EXAMPLELIST2":
                relative = "wishlist_custom.html"
            elif path == "/gp/css/order-history":
                relative = "orders_shell.html"
            elif path == "/your-orders/orders":
                time_filter = (query.get("timeFilter") or [""])[0]
                page = (query.get("page") or [""])[0]
                if time_filter == "year-2026":
                    relative = "orders_2026_page1.html" if page == "1" else "orders_2026_page0.html"
                elif time_filter == "year-2025":
                    relative = "orders_2025.html"
                else:
                    relative = "orders_empty.html"
            if relative is None:
                self.send_error(404)
                return
            body = (AMAZON_FIXTURE_DIR / relative).read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):  # noqa: A002
        return


def start_amazon_fixture_server():
    server = FixtureServer(("127.0.0.1", 0), AmazonFixtureHandler)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


def http_json(url, timeout=5):
    opener = urllib.request.build_opener(NO_PROXY)
    with opener.open(url, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def browser_executable(name, explicit=None):
    if explicit:
        path = Path(explicit)
        if not path.is_file():
            raise SmokeFailure(f"Browser executable not found: {path}")
        return path
    candidates = []
    if name == "edge":
        candidates += [
            Path(os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"))
            / "Microsoft/Edge/Application/msedge.exe",
            Path(os.environ.get("PROGRAMFILES", r"C:\Program Files"))
            / "Microsoft/Edge/Application/msedge.exe",
        ]
        for command in ("microsoft-edge", "microsoft-edge-stable", "msedge"):
            found = shutil.which(command)
            if found:
                candidates.append(Path(found))
    elif name == "chrome":
        candidates += [
            Path(os.environ.get("PROGRAMFILES", r"C:\Program Files"))
            / "Google/Chrome/Application/chrome.exe",
            Path(os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"))
            / "Google/Chrome/Application/chrome.exe",
        ]
        for command in ("google-chrome", "google-chrome-stable", "chrome"):
            found = shutil.which(command)
            if found:
                candidates.append(Path(found))
    elif name == "firefox":
        candidates += [
            Path(os.environ.get("PROGRAMFILES", r"C:\Program Files"))
            / "Mozilla Firefox/firefox.exe",
            Path(os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"))
            / "Mozilla Firefox/firefox.exe",
        ]
        for command in ("firefox", "firefox-esr"):
            found = shutil.which(command)
            if found:
                candidates.append(Path(found))
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise SmokeFailure(f"Could not find a {name} executable; pass --executable.")


def free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def wait_for_debug_port(port, timeout=20):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            version = http_json(f"http://127.0.0.1:{port}/json/version", timeout=1)
            return version
        except Exception:
            time.sleep(0.15)
    raise SmokeFailure("Browser DevTools endpoint did not start.")


def list_page_targets(port):
    targets = http_json(f"http://127.0.0.1:{port}/json/list")
    return [target for target in targets if target.get("type") == "page"]


def find_page_target(port, url_part, timeout=10, absent=False):
    deadline = time.time() + timeout
    while time.time() < deadline:
        targets = list_page_targets(port)
        matching = [target for target in targets if url_part in target.get("url", "")]
        if absent and not matching:
            return None
        if not absent and matching:
            return matching[0]
        time.sleep(0.1)
    if absent:
        raise SmokeFailure(f"A page containing {url_part!r} is still open.")
    raise SmokeFailure(f"No page target containing {url_part!r} appeared.")


def runner_url(
    extension_base, fixture_base, mode, *, flow="test.fixture", netflix_fixture_base=None,
    amazon_fixture_base=None, prime_fixture_base=None, lists_fixture_base=None,
    fixture_page_limit=None, fixture_item_limit=None,
):
    from urllib.parse import urlencode

    params = {"flow": flow, "fixtureBase": fixture_base, "fixtureMode": mode}
    if netflix_fixture_base:
        params["netflixFixtureBase"] = netflix_fixture_base
    if amazon_fixture_base:
        params["amazonFixtureBase"] = amazon_fixture_base
    if prime_fixture_base:
        params["primeFixtureBase"] = prime_fixture_base
    if lists_fixture_base:
        params["listsFixtureBase"] = lists_fixture_base
    if fixture_page_limit is not None:
        params["fixturePageLimit"] = str(fixture_page_limit)
    if fixture_item_limit is not None:
        params["fixtureItemLimit"] = str(fixture_item_limit)
    return f"{extension_base}/runner/runner.html?{urlencode(params)}"


def open_worker_page(port, url_part):
    target = find_page_target(port, url_part)
    page = CDPPage(target["webSocketDebuggerUrl"], label=url_part)
    page.wait("document.readyState === 'complete'", description=f"{url_part} ready")
    return page


def wait_runner_connected(runner):
    runner.wait(
        "document.getElementById('connection-pill')?.dataset.state === 'paired'",
        timeout=12,
        description="runner to show the paired app connection",
    )


# ---------------------------------------------------------------------------
# Scenarios


def run_scenarios(browser, fixture_base, netflix_base, amazon_base, bridge):
    extension_page = browser.page_for_url("about:blank", label="extension page")
    try:
        # Pair through the real popup UI.
        code = bridge.create_pairing_code()["code"]
        extension_page.navigate(f"{browser.extension_base}/popup/popup.html")
        try:
            extension_page.wait(
                "Boolean(document.getElementById('pair-form') && document.getElementById('pair-button'))",
                description="popup controls",
            )
        except SmokeFailure:
            print("  popup debug:", extension_page.eval(
                "JSON.stringify({href: location.href, title: document.title, text: (document.body?.innerText || '').slice(0, 300)})"
            ), file=sys.stderr)
            raise
        extension_page.eval(
            f"document.getElementById('endpoint').value = {json.dumps(bridge.base_url)};"
            f"document.getElementById('pair-code').value = {json.dumps(code)};"
            "document.getElementById('pair-button').click(); true"
        )
        extension_page.wait(
            "document.getElementById('connection-pill')?.dataset.state === 'paired'",
            timeout=12,
            description="popup pairing to complete",
        )
        check(bridge.snapshot()["paired"], "The bridge did not record the popup pairing.")
        check(bridge.snapshot()["client"] in (
            "Graph Knowledge Edge extension", "Graph Knowledge Chrome extension",
            "Graph Knowledge Firefox extension",
        ),
              f"Unexpected paired client label: {bridge.snapshot()['client']!r}")
        print("  popup pairing: ok")

        # The popup's Open import runner button creates a versioned runner URL,
        # which prevents a tab left open across an extension reload from running
        # stale scripts.
        extension_page.eval("document.getElementById('open-runner').click(); true")
        versioned_runner = browser.find_page("/runner/runner.html?v=", timeout=10)
        check("/runner/runner.html?v=" in versioned_runner.get("url", ""),
              f"Popup did not open the versioned runner URL: {versioned_runner.get('url')!r}")
        browser.close_page(versioned_runner)
        print("  popup opens a versioned runner: ok")

        # Scenario 1: automatic sign-in pause, fixture resolves it, Resume completes.
        extension_page.navigate(runner_url(browser.extension_base, fixture_base, "auto"))
        wait_runner_connected(extension_page)
        check(extension_page.eval("document.body.dataset.runState") == "idle", "Runner did not start idle.")
        check(extension_page.eval("document.getElementById('start-button').disabled") is False,
              "Start button should be enabled while paired and idle.")
        extension_page.eval("document.getElementById('start-button').click(); true")
        extension_page.wait(
            "document.body.dataset.runState === 'paused' && document.body.dataset.pauseKind === 'sign_in'",
            timeout=15,
            description="automatic sign-in pause",
        )
        check(extension_page.eval("document.getElementById('pause-banner').hidden") is False,
              "Pause banner is not visible while paused.")
        check("Sign-in needed" in extension_page.eval("document.getElementById('pause-title').textContent"),
              "Pause title does not identify the sign-in step.")
        check("synthetic sign-in" in extension_page.eval("document.getElementById('pause-message').textContent"),
              "Pause message does not describe the synthetic step.")
        fixture_worker = browser.open_page("/fixture/signin.html")
        fixture_worker.eval("document.getElementById('simulate-signin').click(); true")
        fixture_worker.close()
        extension_page.eval("document.getElementById('resume-button').click(); true")
        extension_page.wait(
            "document.body.dataset.runState === 'completed'",
            timeout=15,
            description="completed run after resume",
        )
        check(extension_page.eval("document.body.dataset.coverageStatus") == "complete",
              "Auto-pause scenario did not produce complete coverage.")
        check(extension_page.eval("document.getElementById('pages-visited').textContent") == "3",
              "Auto-pause scenario did not visit three fixture pages.")
        check(extension_page.eval("document.getElementById('result-card').hidden") is False,
              "Coverage result card is not visible.")
        check(extension_page.eval("document.getElementById('pause-banner').hidden") is True,
              "Pause banner is still visible after completion.")
        browser.find_page("/fixture/", absent=True)
        check(bridge.pending_batches() == [], "The test flow unexpectedly sent a batch to the app.")
        print("  automatic pause/resume/complete: ok")

        # Scenario 2: pause is reached, then Stop ends the run as a partial result.
        extension_page.navigate(runner_url(browser.extension_base, fixture_base, "auto"))
        wait_runner_connected(extension_page)
        extension_page.eval("document.getElementById('start-button').click(); true")
        try:
            extension_page.wait(
                "document.body.dataset.runState === 'paused' && document.body.dataset.pauseKind === 'sign_in'",
                timeout=15,
                description="pause before stopping",
            )
        except SmokeFailure:
            print("  stop-pause debug:", extension_page.eval(
                "JSON.stringify({href: location.href, state: document.body.dataset.runState,"
                " pause: document.body.dataset.pauseKind, startDisabled: document.getElementById('start-button').disabled,"
                " delivery: document.body.dataset.deliveryState,"
                " message: document.getElementById('progress-message').textContent,"
                " log: Array.from(document.querySelectorAll('#log-list li')).map(li => li.textContent)})"
            ), file=sys.stderr)
            raise
        extension_page.eval("document.getElementById('stop-button').click(); true")
        extension_page.wait(
            "document.body.dataset.runState === 'stopped'",
            timeout=10,
            description="stopped run",
        )
        check(extension_page.eval("document.body.dataset.coverageStatus") == "partial",
              "Stopped run should produce partial coverage.")
        stop_reason = extension_page.eval("document.getElementById('result-stop-reason').textContent")
        check(stop_reason == "Stopped by user.", f"Unexpected stop reason: {stop_reason!r}")
        check(extension_page.eval("document.getElementById('resume-button').disabled") is True,
              "Resume should be disabled after stop.")
        browser.find_page("/fixture/", absent=True)
        print("  stop while paused: ok")

        # Scenario 3: manual Pause while the flow is waiting, then Resume and finish.
        extension_page.navigate(runner_url(browser.extension_base, fixture_base, "manual"))
        wait_runner_connected(extension_page)
        extension_page.eval("document.getElementById('start-button').click(); true")
        extension_page.wait(
            "document.body.dataset.runState === 'running'"
            " && document.getElementById('progress-message').textContent.includes('Waiting for the synthetic')",
            timeout=15,
            description="flow waiting for the manual signal",
        )
        extension_page.eval("document.getElementById('pause-button').click(); true")
        extension_page.wait(
            "document.body.dataset.runState === 'paused' && document.body.dataset.pauseKind === 'manual'",
            timeout=8,
            description="manual pause",
        )
        check("Paused" in extension_page.eval("document.getElementById('pause-title').textContent"),
              "Manual pause title was not shown.")
        check(extension_page.eval("document.getElementById('resume-button').disabled") is False,
              "Resume should be enabled while paused.")
        extension_page.eval("document.getElementById('resume-button').click(); true")
        extension_page.wait(
            "document.body.dataset.runState === 'running'",
            timeout=8,
            description="resume from manual pause",
        )
        wait_worker = browser.open_page("/fixture/wait.html")
        wait_worker.eval("document.getElementById('set-ready').click(); true")
        wait_worker.close()
        extension_page.wait(
            "document.body.dataset.runState === 'completed'",
            timeout=15,
            description="completion after manual pause",
        )
        check(extension_page.eval("document.body.dataset.coverageStatus") == "complete",
              "Manual-pause scenario did not complete with complete coverage.")
        check(extension_page.eval("document.getElementById('pages-visited').textContent") == "3",
              "Manual-pause scenario did not visit three fixture pages.")
        browser.find_page("/fixture/", absent=True)
        print("  manual pause/resume/complete: ok")

        # Scenario 4: an allowed link redirects outside the allowed path prefix.
        # The runner pauses as "unexpected", reads nothing there, and can resume
        # once the user brings the working tab back to an allowed page.
        extension_page.navigate(runner_url(browser.extension_base, fixture_base, "unexpected"))
        wait_runner_connected(extension_page)
        extension_page.eval("document.getElementById('start-button').click(); true")
        extension_page.wait(
            "document.body.dataset.runState === 'paused' && document.body.dataset.pauseKind === 'unexpected'",
            timeout=15,
            description="unexpected-page pause after redirect",
        )
        check("Unexpected page" in extension_page.eval("document.getElementById('pause-title').textContent"),
              "Unexpected-page pause title was not shown.")
        check("/outside.html" in extension_page.eval("document.getElementById('pause-message').textContent"),
              "Unexpected-page message does not show the safe path label.")
        outside_worker = browser.open_page("/outside.html")
        outside_worker.navigate(fixture_base + "/final.html")
        outside_worker.close()
        extension_page.eval("document.getElementById('resume-button').click(); true")
        extension_page.wait(
            "document.body.dataset.runState === 'completed'",
            timeout=15,
            description="completion after returning from an unexpected page",
        )
        check(extension_page.eval("document.body.dataset.coverageStatus") == "complete",
              "Unexpected-page recovery did not complete with complete coverage.")
        check(extension_page.eval("document.getElementById('pages-visited').textContent") == "2",
              "Unexpected-page scenario should read only the two allowed fixture pages.")
        browser.find_page("/outside.html", absent=True)
        print("  unexpected page pause/recover/complete: ok")

        # Scenario 5: a link that points outside the allowlist is blocked before
        # navigation. The run fails with a visible reason and cleans up the tab.
        extension_page.navigate(runner_url(browser.extension_base, fixture_base, "blocked"))
        wait_runner_connected(extension_page)
        extension_page.eval("document.getElementById('start-button').click(); true")
        extension_page.wait(
            "document.body.dataset.runState === 'failed'",
            timeout=15,
            description="failed run for a blocked link",
        )
        check(extension_page.eval("document.body.dataset.coverageStatus") == "failed",
              "Blocked-link run should produce failed coverage.")
        blocked_reason = extension_page.eval("document.getElementById('result-stop-reason').textContent")
        check("Blocked navigation outside this flow" in blocked_reason,
              f"Blocked-link reason was not shown: {blocked_reason!r}")
        browser.find_page("/fixture/", absent=True)
        browser.find_page("/outside.html", absent=True)
        print("  disallowed link blocked before navigation: ok")

        # Scenario 6: the shared Netflix viewing-history flow, pointed at the
        # harmless synthetic Netflix fixture pages. Confirming the profile pauses
        # the run; Resuming follows profiles -> settings -> history, expands all
        # three pages, aggregates a rewatch, and delivers a validated batch.
        netflix_url = runner_url(
            browser.extension_base, fixture_base, "auto",
            flow="netflix.viewing_history.fixture",
            netflix_fixture_base=netflix_base,
        )
        extension_page.navigate(netflix_url)
        wait_runner_connected(extension_page)
        check(extension_page.eval("document.body.dataset.selectedFlow") == "netflix.viewing_history.fixture",
              "The Netflix fixture flow was not selected.")
        check("Netflix fixture flow" in extension_page.eval("document.getElementById('flow-label').textContent"),
              "The selected flow label was not shown.")
        extension_page.eval("document.getElementById('start-button').click(); true")
        try:
            extension_page.wait(
                "document.body.dataset.runState === 'paused' && document.body.dataset.pauseKind === 'confirm_profile'",
                timeout=20,
                description="profile confirmation pause",
            )
        except SmokeFailure:
            print("  netflix debug:", extension_page.eval(
                "JSON.stringify({state: document.body.dataset.runState, pause: document.body.dataset.pauseKind,"
                " message: document.getElementById('progress-message').textContent,"
                " log: Array.from(document.querySelectorAll('#log-list li')).map(li => li.textContent)})"
            ), file=sys.stderr)
            raise
        check("Confirm profile" in extension_page.eval("document.getElementById('pause-title').textContent"),
              "Profile confirmation pause title was not shown.")
        check("Synthetic Profile" in extension_page.eval("document.getElementById('pause-message').textContent"),
              "The active profile name was not shown for confirmation.")
        extension_page.eval("document.getElementById('resume-button').click(); true")
        try:
            extension_page.wait(
                "document.body.dataset.runState === 'completed'",
                timeout=45,
                description="completed Netflix fixture run",
            )
        except SmokeFailure:
            print("  netflix debug:", extension_page.eval(
                "JSON.stringify({state: document.body.dataset.runState, pause: document.body.dataset.pauseKind,"
                " message: document.getElementById('progress-message').textContent,"
                " log: Array.from(document.querySelectorAll('#log-list li')).map(li => li.textContent)})"
            ), file=sys.stderr)
            raise
        extension_page.wait(
            "document.body.dataset.deliveryState === 'accepted'",
            timeout=15,
            description="Netflix fixture batch delivery",
        )
        check(extension_page.eval("document.body.dataset.coverageStatus") == "complete",
              "Netflix fixture run did not produce complete coverage.")
        check(extension_page.eval("document.getElementById('pages-visited').textContent") == "6",
              "Netflix fixture should report three history and three ratings pages read.")
        check(extension_page.eval("document.getElementById('records-read').textContent") == "7",
              "Netflix fixture should report seven aggregated titles including one rated-only title.")
        check(extension_page.eval("document.getElementById('result-resources').textContent") == "7",
              "Coverage card should report seven unique resources.")
        check(extension_page.eval("document.getElementById('result-interactions').textContent") == "12",
              "Coverage card should report twelve interactions (six watched and six rated).")
        expect_missing = ("/browse", "/settings/viewed/", "/settings/rated/", "/title/")
        for path_part in expect_missing:
            browser.find_page(path_part, absent=True)
        batches = bridge.pending_batches()
        check(len(batches) == 1, f"Expected one delivered Netflix batch, got {len(batches)}.")
        batch = batches[0]["batch"]
        check(batch["source"] == "netflix", "Delivered batch has the wrong source.")
        check(batch["context"].get("profile") == "Synthetic Profile", "Batch profile context is missing.")
        check(len(batch["flows"]) == 2,
              f"Expected viewing-history and ratings flows, got {len(batch['flows'])}.")
        flow = batch["flows"][0]
        check(flow["flow"] == "netflix.viewing_history" and flow["status"] == "complete",
              "Delivered Netflix viewing-history flow coverage is wrong.")
        check(flow["dateRange"] == {"first": "2025-01-01", "last": "2026-12-31"},
              f"Unexpected date range: {flow['dateRange']!r}")
        check(len(flow["resources"]) == 6 and len(flow["interactions"]) == 6,
              "Delivered Netflix batch has the wrong record counts.")
        resources = {item["key"]: item for item in flow["resources"]}
        film = resources["title:81000001"]
        check(film["type"] == "video" and film["name"] == "Synthetic Film One",
              f"Unexpected resource: {film!r}")
        check(film["url"] == "https://www.netflix.com/title/81000001", "Resource URL is wrong.")
        check(film.get("genres") == ["Comedies", "Action & Adventure Movies"],
              f"Genres were not read for the film: {film.get('genres')!r}")
        series_genres = ["Sitcoms", "Sci-Fi Series", "Comedy Series", "Action & Adventure Series"]
        check(resources["title:81000002"].get("genres") == series_genres,
              f"Series genres were not read: {resources['title:81000002'].get('genres')!r}")
        check(resources["title:81000005"].get("genres") == series_genres,
              "A later episode of the same series did not reuse the series genres.")
        check(resources["title:81000003"].get("genres") == ["Documentaries"],
              "Film Two genres are wrong.")
        check(resources["title:81000006"].get("genres") == ["Documentaries"],
              "Film Four genres are wrong.")
        interactions = {item["resource"]: item for item in flow["interactions"]}
        rewatch = interactions["title:81000001"]
        check(rewatch == {
            "resource": "title:81000001", "kind": "watched", "count": 2,
            "first": "2026-12-20", "last": "2026-12-31",
        }, f"Rewatch was not aggregated correctly: {rewatch!r}")
        check(interactions["title:81000002"]["first"] == "2026-12-30",
              "Episode date was not parsed correctly.")
        ratings_flow = batch["flows"][1]
        check(ratings_flow["flow"] == "netflix.ratings"
              and ratings_flow["status"] == "complete",
              "Delivered Netflix ratings flow coverage is wrong.")
        check(ratings_flow["dateRange"] == {"first": "2025-02-02", "last": "2027-01-02"},
              f"Unexpected ratings date range: {ratings_flow['dateRange']!r}")
        check(len(ratings_flow["resources"]) == 6
              and len(ratings_flow["interactions"]) == 6,
              "Delivered ratings flow has the wrong record counts.")
        rating_resources = {item["key"]: item for item in ratings_flow["resources"]}
        check("title:81000007" in rating_resources,
              "Ratings-only title was not declared in the ratings flow.")
        check("title:81000007" not in resources,
              "Ratings-only title should not be declared in the viewing-history flow.")
        rated_only = rating_resources["title:81000007"]
        check(rated_only["type"] == "video" and rated_only["name"] == "Synthetic Film Five",
              f"Unexpected ratings-only resource: {rated_only!r}")
        check(rated_only.get("genres") == ["Thrillers", "Mysteries"],
              f"Genres were not read for the ratings-only title: {rated_only.get('genres')!r}")
        check(rating_resources["title:81000002"].get("genres") == series_genres,
              "A rated episode did not carry its series genres.")
        ratings = {item["resource"]: item for item in ratings_flow["interactions"]}
        check(ratings["title:81000001"] == {
            "resource": "title:81000001", "kind": "rated",
            "rating": "twoThumbsUp", "date": "2027-01-02",
        }, f"Two-thumbs-up rating was not extracted correctly: {ratings['title:81000001']!r}")
        check(ratings["title:81000002"] == {
            "resource": "title:81000002", "kind": "rated",
            "rating": "thumbsUp", "date": "2026-12-28",
        }, f"Thumbs-up rating was not extracted correctly: {ratings['title:81000002']!r}")
        check(ratings["title:81000007"] == {
            "resource": "title:81000007", "kind": "rated",
            "rating": "thumbsDown", "date": "2026-12-15",
        }, f"Thumbs-down rating was not extracted correctly: {ratings['title:81000007']!r}")
        print("  Netflix fixture flow, profile confirmation and batch delivery: ok")

        # Scenario 7: reaching the configured page limit pauses with two explicit
        # choices. Finishing at the pause exports everything read so far as a
        # partial batch instead of an empty file.
        partial_url = runner_url(
            browser.extension_base, fixture_base, "auto",
            flow="netflix.viewing_history.fixture",
            netflix_fixture_base=netflix_base,
            fixture_page_limit=2,
        )
        extension_page.navigate(partial_url)
        wait_runner_connected(extension_page)
        extension_page.eval("document.getElementById('start-button').click(); true")
        extension_page.wait(
            "document.body.dataset.runState === 'paused' && document.body.dataset.pauseKind === 'confirm_profile'",
            timeout=20,
            description="profile confirmation pause for the page-limited run",
        )
        extension_page.eval("document.getElementById('resume-button').click(); true")
        extension_page.wait(
            "document.body.dataset.runState === 'paused' && document.body.dataset.pauseKind === 'page_limit'",
            timeout=20,
            description="page-limit pause",
        )
        check("Page limit reached" in extension_page.eval(
            "document.getElementById('pause-title').textContent"
        ), "Page-limit pause title was not shown.")
        page_limit_message = extension_page.eval("document.getElementById('pause-message').textContent")
        check("2-page limit" in page_limit_message and "5 titles" in page_limit_message,
              f"Page-limit message did not report collected progress: {page_limit_message!r}")
        check(extension_page.eval("document.getElementById('resume-button').textContent")
              == "Get 100 more pages", "Get-more-pages button was not offered at the limit.")
        check(extension_page.eval("document.getElementById('resume-all-button').hidden") is False
              and extension_page.eval("document.getElementById('resume-all-button').textContent")
              == "Get all remaining pages",
              "The option to get all remaining pages was not offered at the limit.")
        check(extension_page.eval("document.getElementById('stop-button').textContent")
              == "Finish & export current selection", "Export-current-selection option was not offered.")
        check(extension_page.eval("document.getElementById('pause-button').disabled") is True,
              "Pause should be disabled at the page-limit pause.")
        extension_page.eval("document.getElementById('stop-button').click(); true")
        try:
            extension_page.wait(
                "document.body.dataset.runState === 'partial'",
                timeout=40,
                description="partial Netflix fixture run after finishing at the page limit",
            )
        except SmokeFailure:
            print("  finish-limit debug:", extension_page.eval(
                "JSON.stringify({state: document.body.dataset.runState, pause: document.body.dataset.pauseKind,"
                " delivery: document.body.dataset.deliveryState,"
                " message: document.getElementById('progress-message').textContent,"
                " log: Array.from(document.querySelectorAll('#log-list li')).map(li => li.textContent)})"
            ), file=sys.stderr)
            raise
        extension_page.wait(
            "document.body.dataset.deliveryState === 'accepted'",
            timeout=15,
            description="partial Netflix fixture batch delivery",
        )
        check(extension_page.eval("document.body.dataset.coverageStatus") == "partial",
              "Finishing at the page limit should have partial coverage.")
        partial_reason = extension_page.eval("document.getElementById('result-stop-reason').textContent")
        check("Finished at the 2-page limit" in partial_reason,
              f"Partial stop reason was not shown: {partial_reason!r}")
        check(extension_page.eval("document.getElementById('result-resources').textContent") == "5",
              "Partial run should export the five titles collected across two pages.")
        check(extension_page.eval("document.getElementById('result-interactions').textContent") == "5",
              "Partial run should export the five aggregated interactions collected so far.")
        batches = bridge.pending_batches()
        check(len(batches) == 2, f"Expected two delivered batches, got {len(batches)}.")
        partial_flow = batches[1]["batch"]["flows"][0]
        check(partial_flow["status"] == "partial"
              and "Finished at the 2-page limit" in partial_flow["stopReason"],
              "Delivered partial batch does not carry its stop reason.")
        check(len(partial_flow["resources"]) == 5 and len(partial_flow["interactions"]) == 5,
              "Delivered partial batch should contain all data read so far.")
        check(len(batches[1]["batch"]["flows"]) == 2
              and batches[1]["batch"]["flows"][1]["flow"] == "netflix.ratings"
              and batches[1]["batch"]["flows"][1]["status"] == "skipped",
              "Finishing at the history page limit should mark ratings as skipped.")
        partial_resources = {item["key"]: item for item in partial_flow["resources"]}
        check(partial_resources["title:81000002"].get("genres") == series_genres,
              "Finishing at the page limit should still enrich genres for collected titles.")
        check(partial_resources["title:81000001"].get("genres") == ["Comedies", "Action & Adventure Movies"],
              "Finishing at the page limit lost the film genres.")
        check(partial_flow["dateRange"] == {"first": "2026-10-05", "last": "2026-12-31"},
              f"Unexpected partial date range: {partial_flow['dateRange']!r}")
        check(any("5 titles and 6 entries were kept" in warning for warning in partial_flow["warnings"]),
              "Delivered partial batch is missing the collected-data warning.")
        browser.find_page("/settings/viewed/", absent=True)
        print("  page-limit pause can finish and export collected data: ok")

        # Scenario 8: Get 100 more pages at the same pause continues the run and
        # completes with the full history.
        more_url = runner_url(
            browser.extension_base, fixture_base, "auto",
            flow="netflix.viewing_history.fixture",
            netflix_fixture_base=netflix_base,
            fixture_page_limit=2,
        )
        extension_page.navigate(more_url)
        wait_runner_connected(extension_page)
        extension_page.eval("document.getElementById('start-button').click(); true")
        extension_page.wait(
            "document.body.dataset.runState === 'paused' && document.body.dataset.pauseKind === 'confirm_profile'",
            timeout=20,
            description="profile confirmation pause for the continue-past-limit run",
        )
        extension_page.eval("document.getElementById('resume-button').click(); true")
        extension_page.wait(
            "document.body.dataset.runState === 'paused' && document.body.dataset.pauseKind === 'page_limit'",
            timeout=20,
            description="page-limit pause before getting more pages",
        )
        extension_page.eval("document.getElementById('resume-button').click(); true")
        extension_page.wait(
            "document.body.dataset.runState === 'completed'",
            timeout=40,
            description="completion after choosing to get more pages",
        )
        extension_page.wait(
            "document.body.dataset.deliveryState === 'accepted'",
            timeout=15,
            description="full Netflix fixture batch delivery after getting more pages",
        )
        check(extension_page.eval("document.body.dataset.coverageStatus") == "complete",
              "Getting more pages should allow a complete result.")
        check(extension_page.eval("document.getElementById('pages-visited').textContent") == "6",
              "Continuing past the page limit should finish all history and ratings pages.")
        check(extension_page.eval("document.getElementById('result-resources').textContent") == "7",
              "Continued run should include all seven title resources.")
        batches = bridge.pending_batches()
        check(len(batches) == 3, f"Expected three delivered batches, got {len(batches)}.")
        check(len(batches[2]["batch"]["flows"]) == 2,
              "Continued run should include both the viewing-history and ratings flows.")
        full_flow = batches[2]["batch"]["flows"][0]
        check(full_flow["status"] == "complete" and len(full_flow["resources"]) == 6
              and len(full_flow["interactions"]) == 6,
              "Delivered batch after getting more pages is not complete.")
        check(full_flow["dateRange"] == {"first": "2025-01-01", "last": "2026-12-31"},
              "Continued run has the wrong date range.")
        browser.find_page("/settings/viewed/", absent=True)
        print("  page-limit pause can get 100 more pages and complete: ok")

        # The popup's Last run card should now say where the batch went.
        extension_page.navigate(f"{browser.extension_base}/popup/popup.html")
        extension_page.wait(
            "document.getElementById('last-run-delivery')"
            " && !document.getElementById('last-run-delivery').hidden",
            timeout=10,
            description="last-run delivery line in the popup",
        )
        popup_delivery = extension_page.eval("document.getElementById('last-run-delivery').textContent")
        check(popup_delivery.startswith("Sent to the app") and "Review" in popup_delivery,
              f"Popup last-run delivery guidance is wrong: {popup_delivery!r}")
        print("  popup last-run card reports the delivery target: ok")

        # Scenario 8b: Get all remaining pages ignores the 100-page pause threshold
        # and reads through to the end in one go.
        all_url = runner_url(
            browser.extension_base, fixture_base, "auto",
            flow="netflix.viewing_history.fixture",
            netflix_fixture_base=netflix_base,
            fixture_page_limit=1,
        )
        extension_page.navigate(all_url)
        wait_runner_connected(extension_page)
        extension_page.eval("document.getElementById('start-button').click(); true")
        extension_page.wait(
            "document.body.dataset.runState === 'paused' && document.body.dataset.pauseKind === 'confirm_profile'",
            timeout=20,
            description="profile confirmation pause before getting all remaining pages",
        )
        extension_page.eval("document.getElementById('resume-button').click(); true")
        extension_page.wait(
            "document.body.dataset.runState === 'paused' && document.body.dataset.pauseKind === 'page_limit'",
            timeout=20,
            description="page-limit pause before getting all remaining pages",
        )
        check(extension_page.eval("document.getElementById('resume-all-button').hidden") is False,
              "Get all remaining pages should be visible at the page-limit pause.")
        extension_page.eval("document.getElementById('resume-all-button').click(); true")
        extension_page.wait(
            "document.body.dataset.runState === 'completed'",
            timeout=40,
            description="completion after getting all remaining pages",
        )
        extension_page.wait(
            "document.body.dataset.deliveryState === 'accepted'",
            timeout=15,
            description="delivery after getting all remaining pages",
        )
        check(extension_page.eval("document.body.dataset.coverageStatus") == "complete",
              "Get all remaining pages should complete with complete coverage.")
        check(extension_page.eval("document.getElementById('pages-visited').textContent") == "6",
              "Get all remaining pages should read through all history and ratings pages.")
        check(extension_page.eval("document.getElementById('result-resources').textContent") == "7",
              "Get all remaining pages should include all seven resources.")
        batches = bridge.pending_batches()
        check(len(batches) == 4, f"Expected four delivered batches, got {len(batches)}.")
        all_flow = batches[3]["batch"]["flows"][0]
        check(all_flow["status"] == "complete" and len(all_flow["resources"]) == 6,
              "The get-all run did not deliver a complete batch.")
        browser.find_page("/settings/viewed/", absent=True)
        print("  Get all remaining pages completes without another limit pause: ok")

        # Scenario 9: Stop while the flow is still running exports whatever has
        # already been read. The fixture delays its Show more update by 350 ms,
        # giving a deterministic window after the first page has been recorded.
        stop_running_url = runner_url(
            browser.extension_base, fixture_base, "auto",
            flow="netflix.viewing_history.fixture",
            netflix_fixture_base=netflix_base,
        )
        extension_page.navigate(stop_running_url)
        wait_runner_connected(extension_page)
        extension_page.eval("document.getElementById('start-button').click(); true")
        extension_page.wait(
            "document.body.dataset.runState === 'paused' && document.body.dataset.pauseKind === 'confirm_profile'",
            timeout=20,
            description="profile confirmation pause before stopping a running collection",
        )
        extension_page.eval("document.getElementById('resume-button').click(); true")
        extension_page.wait(
            "document.body.dataset.runState === 'running'"
            " && Number(document.getElementById('records-read').textContent) >= 3",
            timeout=20,
            description="running collection with first-page records available",
        )
        check(extension_page.eval("document.getElementById('stop-button').textContent") == "Stop & export",
              "A running batch-producing flow should offer Stop & export.")
        extension_page.eval("document.getElementById('stop-button').click(); true")
        extension_page.wait(
            "document.body.dataset.runState === 'partial'",
            timeout=20,
            description="partial result after Stop & export while running",
        )
        extension_page.wait(
            "document.body.dataset.deliveryState === 'accepted'",
            timeout=15,
            description="running-stop partial batch delivery",
        )
        stop_reason = extension_page.eval("document.getElementById('result-stop-reason').textContent")
        check("Stopped by user after reading" in stop_reason,
              f"Running-stop partial reason was not shown: {stop_reason!r}")
        batches = bridge.pending_batches()
        check(len(batches) == 5, f"Expected five delivered batches, got {len(batches)}.")
        running_stop_flow = batches[4]["batch"]["flows"][0]
        check(running_stop_flow["status"] == "partial",
              "Stop & export while running should deliver a partial batch.")
        check(3 <= len(running_stop_flow["resources"]) <= 5,
              f"Running-stop batch should keep the pages read before Stop (got {len(running_stop_flow['resources'])} resources).")
        check(len(running_stop_flow["interactions"]) == len(running_stop_flow["resources"]),
              "Running-stop batch should keep matching watched interactions.")
        check(any("Stopped by user after reading" in warning for warning in running_stop_flow["warnings"]),
              "Running-stop batch is missing its stop warning.")
        browser.find_page("/settings/viewed/", absent=True)
        print("  Stop & export while running keeps collected data: ok")

        # Scenario 9b: the shared Amazon.co.uk orders flow against the harmless
        # local fixture pages. It reads year filters, deduplicates product links,
        # follows pagination, skips an empty year, aggregates purchases and
        # delivers one amazon.orders batch without leaking order header fields.
        amazon_url = runner_url(
            browser.extension_base, fixture_base, "auto",
            flow="amazon.orders.fixture",
            amazon_fixture_base=amazon_base,
        )
        extension_page.navigate(amazon_url)
        wait_runner_connected(extension_page)
        check(extension_page.eval("document.body.dataset.selectedFlow") == "amazon.orders.fixture",
              "The Amazon fixture flow was not selected.")
        check("Amazon orders fixture flow" in extension_page.eval(
            "document.getElementById('flow-label').textContent"
        ), "The selected Amazon fixture flow label was not shown.")
        extension_page.eval("document.getElementById('start-button').click(); true")
        try:
            extension_page.wait(
                "document.body.dataset.runState === 'completed'",
                timeout=35,
                description="completed Amazon fixture run",
            )
        except SmokeFailure:
            print("  amazon debug:", extension_page.eval(
                "JSON.stringify({state: document.body.dataset.runState, pause: document.body.dataset.pauseKind,"
                " message: document.getElementById('progress-message').textContent,"
                " log: Array.from(document.querySelectorAll('#log-list li')).map(li => li.textContent)})"
            ), file=sys.stderr)
            raise
        extension_page.wait(
            "document.body.dataset.deliveryState === 'accepted'",
            timeout=15,
            description="Amazon fixture batch delivery",
        )
        check(extension_page.eval("document.body.dataset.coverageStatus") == "complete",
              "Amazon fixture run did not produce complete coverage.")
        check(extension_page.eval("document.getElementById('pages-visited').textContent") == "4",
              "Amazon fixture should report four orders pages (including the empty year).")
        check(extension_page.eval("document.getElementById('records-read').textContent") == "5",
              "Amazon fixture should report five unique items.")
        check(extension_page.eval("document.getElementById('result-resources').textContent") == "5",
              "Amazon coverage card should report five item resources.")
        check(extension_page.eval("document.getElementById('result-interactions').textContent") == "5",
              "Amazon coverage card should report five purchased interactions.")
        for path_part in ("/gp/css/order-history", "/your-orders/orders"):
            browser.find_page(path_part, absent=True)
        batches = bridge.pending_batches()
        check(len(batches) == 6, f"Expected six delivered batches, got {len(batches)}.")
        amazon_batch = batches[5]["batch"]
        check(amazon_batch["source"] == "amazon.co.uk", "Amazon batch has the wrong source.")
        check(len(amazon_batch["flows"]) == 1, "Amazon fixture batch should carry one flow.")
        amazon_flow = amazon_batch["flows"][0]
        check(amazon_flow["flow"] == "amazon.orders" and amazon_flow["status"] == "complete",
              "Amazon orders flow coverage is wrong.")
        check(amazon_flow["dateRange"] == {"first": "2025-11-20", "last": "2026-12-30"},
              f"Unexpected Amazon date range: {amazon_flow['dateRange']!r}")
        check(len(amazon_flow["resources"]) == 5 and len(amazon_flow["interactions"]) == 5,
              "Amazon orders batch has the wrong record counts.")
        amazon_resources = {item["key"]: item for item in amazon_flow["resources"]}
        check(amazon_resources["product:B000000001"]["name"] == "Synthetic Product One"
              and amazon_resources["product:B000000001"]["type"] == "grocery"
              and amazon_resources["product:B000000001"]["categories"] == ["Grocery", "Drinks"]
              and amazon_resources["product:B000000001"]["url"]
              == "https://www.amazon.co.uk/dp/B000000001",
              f"Unexpected Amazon resource: {amazon_resources['product:B000000001']!r}")
        expected_items = {
            "product:B000000002": ("device", ["Electronics & Photo", "Headphones"]),
            "product:B000000003": ("clothing", ["Clothing", "Men's Clothing"]),
            "product:B000000004": ("household", ["Home & Kitchen", "Bedding"]),
            "product:B000000005": ("book", [
                "Books", "University Textbooks", "Medicine & Health Sciences",
                "Medicine", "Basic Sciences", "Neuroscience",
            ]),
        }
        for key, (item_type, categories) in expected_items.items():
            check(amazon_resources[key]["type"] == item_type
                  and amazon_resources[key].get("categories") == categories,
                  f"Unexpected category mapping for {key}: {amazon_resources[key]!r}")
        check(set(amazon_resources) == {
            "product:B000000001", "product:B000000002",
            "product:B000000003", "product:B000000004", "product:B000000005",
        }, f"Unexpected Amazon product keys: {sorted(amazon_resources)!r}")
        amazon_interactions = {item["resource"]: item for item in amazon_flow["interactions"]}
        check(amazon_interactions["product:B000000001"] == {
            "resource": "product:B000000001", "kind": "purchased",
            "count": 2, "first": "2026-01-15", "last": "2026-12-30",
        }, f"Product One purchase history is wrong: {amazon_interactions['product:B000000001']!r}")
        check(amazon_interactions["product:B000000002"] == {
            "resource": "product:B000000002", "kind": "purchased",
            "count": 1, "first": "2026-12-30", "last": "2026-12-30",
        }, f"Product Two purchase history is wrong: {amazon_interactions['product:B000000002']!r}")
        check(amazon_interactions["product:B000000003"] == {
            "resource": "product:B000000003", "kind": "purchased",
            "count": 2, "first": "2025-11-20", "last": "2026-12-30",
        }, f"Product Three purchase history is wrong: {amazon_interactions['product:B000000003']!r}")
        check(amazon_interactions["product:B000000004"] == {
            "resource": "product:B000000004", "kind": "purchased",
            "count": 1, "first": "2026-01-15", "last": "2026-01-15",
        }, f"Product Four purchase history is wrong: {amazon_interactions['product:B000000004']!r}")
        check(amazon_interactions["product:B000000005"] == {
            "resource": "product:B000000005", "kind": "purchased",
            "count": 1, "first": "2025-11-20", "last": "2025-11-20",
        }, f"Book purchase history is wrong: {amazon_interactions['product:B000000005']!r}")
        amazon_text = json.dumps(amazon_batch)
        for sensitive in ("Synthetic Recipient", "000-0000000-0000000", "12.34"):
            check(sensitive not in amazon_text,
                  f"Amazon batch unexpectedly contained order header field {sensitive!r}.")
        print("  Amazon orders fixture flow and batch delivery: ok")

        # Scenario 9c: finishing at an Amazon orders page limit exports the
        # pages already read as a partial batch.
        amazon_limit_url = runner_url(
            browser.extension_base, fixture_base, "auto",
            flow="amazon.orders.fixture",
            amazon_fixture_base=amazon_base,
            fixture_page_limit=1,
        )
        extension_page.navigate(amazon_limit_url)
        wait_runner_connected(extension_page)
        extension_page.eval("document.getElementById('start-button').click(); true")
        extension_page.wait(
            "document.body.dataset.runState === 'paused' && document.body.dataset.pauseKind === 'page_limit'",
            timeout=25,
            description="Amazon orders page-limit pause",
        )
        amazon_limit_message = extension_page.eval("document.getElementById('pause-message').textContent")
        check("1-page limit" in amazon_limit_message and "3 products" in amazon_limit_message
              and "2 order cards" in amazon_limit_message,
              f"Amazon page-limit message did not report progress: {amazon_limit_message!r}")
        check(extension_page.eval("document.getElementById('stop-button').textContent")
              == "Finish & export current selection",
              "Amazon page-limit export option was not offered.")
        extension_page.eval("document.getElementById('stop-button').click(); true")
        extension_page.wait(
            "document.body.dataset.runState === 'partial'",
            timeout=25,
            description="partial Amazon fixture run after finishing at the page limit",
        )
        extension_page.wait(
            "document.body.dataset.deliveryState === 'accepted'",
            timeout=15,
            description="partial Amazon batch delivery",
        )
        check(extension_page.eval("document.body.dataset.coverageStatus") == "partial",
              "Finishing at the Amazon page limit should be partial.")
        check(extension_page.eval("document.getElementById('result-resources').textContent") == "3",
              "Partial Amazon run should export the three products read on the first page.")
        amazon_partial_reason = extension_page.eval(
            "document.getElementById('result-stop-reason').textContent"
        )
        check("Finished at the 1-page limit" in amazon_partial_reason,
              f"Amazon partial stop reason was not shown: {amazon_partial_reason!r}")
        batches = bridge.pending_batches()
        check(len(batches) == 7, f"Expected seven delivered batches, got {len(batches)}.")
        amazon_partial_flow = batches[6]["batch"]["flows"][0]
        check(amazon_partial_flow["flow"] == "amazon.orders"
              and amazon_partial_flow["status"] == "partial"
              and len(amazon_partial_flow["resources"]) == 3
              and len(amazon_partial_flow["interactions"]) == 3,
              "Partial Amazon batch has the wrong flow or record counts.")
        check(amazon_partial_flow["dateRange"] == {"first": "2026-12-30", "last": "2026-12-30"},
              f"Unexpected partial Amazon date range: {amazon_partial_flow['dateRange']!r}")
        partial_types = {item["key"]: item["type"] for item in amazon_partial_flow["resources"]}
        check(partial_types == {
            "product:B000000001": "grocery",
            "product:B000000002": "device",
            "product:B000000003": "clothing",
        }, f"Partial Amazon run did not enrich item categories: {partial_types!r}")
        check(any("Finished at the 1-page limit" in warning
                  for warning in amazon_partial_flow["warnings"]),
              "Partial Amazon batch is missing its page-limit warning.")
        for path_part in ("/gp/css/order-history", "/your-orders/orders"):
            browser.find_page(path_part, absent=True)
        print("  Amazon orders page-limit pause can finish and export collected data: ok")

        # Scenario 9d: Prime Video watch history fixture flow: confirm profile,
        # read infinite-scroll pages, aggregate movies/series and deliver a batch.
        prime_url = runner_url(
            browser.extension_base, fixture_base, "auto",
            flow="amazon.prime_video.watch_history.fixture",
            prime_fixture_base=amazon_base,
        )
        extension_page.navigate(prime_url)
        wait_runner_connected(extension_page)
        check(extension_page.eval("document.body.dataset.selectedFlow")
              == "amazon.prime_video.watch_history.fixture",
              "The Prime Video fixture flow was not selected.")
        check("Prime Video fixture flow" in extension_page.eval(
            "document.getElementById('flow-label').textContent"
        ), "The selected Prime Video fixture flow label was not shown.")
        extension_page.eval("document.getElementById('start-button').click(); true")
        extension_page.wait(
            "document.body.dataset.runState === 'paused' && document.body.dataset.pauseKind === 'confirm_profile'",
            timeout=20,
            description="Prime Video profile confirmation pause",
        )
        check("Synthetic Profile" in extension_page.eval(
            "document.getElementById('pause-message').textContent"
        ), "The active Prime Video profile name was not shown for confirmation.")
        extension_page.eval("document.getElementById('resume-button').click(); true")
        try:
            extension_page.wait(
                "document.body.dataset.runState === 'completed'",
                timeout=35,
                description="completed Prime Video fixture run",
            )
        except SmokeFailure:
            print("  prime debug:", extension_page.eval(
                "JSON.stringify({state: document.body.dataset.runState, pause: document.body.dataset.pauseKind,"
                " message: document.getElementById('progress-message').textContent,"
                " log: Array.from(document.querySelectorAll('#log-list li')).map(li => li.textContent)})"
            ), file=sys.stderr)
            raise
        extension_page.wait(
            "document.body.dataset.deliveryState === 'accepted'",
            timeout=15,
            description="Prime Video fixture batch delivery",
        )
        check(extension_page.eval("document.body.dataset.coverageStatus") == "complete",
              "Prime Video fixture run did not produce complete coverage.")
        check(extension_page.eval("document.getElementById('pages-visited').textContent") == "2",
              "Prime Video fixture should report two scroll batches.")
        check(extension_page.eval("document.getElementById('records-read').textContent") == "4",
              "Prime Video fixture should report four unique titles.")
        check(extension_page.eval("document.getElementById('result-resources').textContent") == "4",
              "Prime Video coverage card should report four resources.")
        check(extension_page.eval("document.getElementById('result-interactions').textContent") == "4",
              "Prime Video coverage card should report four watched interactions.")
        browser.find_page("/gp/video/settings/watch-history", absent=True)
        batches = bridge.pending_batches()
        check(len(batches) == 8, f"Expected eight delivered batches, got {len(batches)}.")
        prime_batch = batches[7]["batch"]
        check(prime_batch["source"] == "amazon.co.uk", "Prime Video batch has the wrong source.")
        check(len(prime_batch["flows"]) == 1, "Prime Video batch should carry one flow.")
        prime_flow = prime_batch["flows"][0]
        check(prime_flow["flow"] == "amazon.prime_video.watch_history"
              and prime_flow["status"] == "complete",
              "Prime Video flow coverage is wrong.")
        check(prime_flow["dateRange"] == {"first": "2026-08-01", "last": "2026-12-31"},
              f"Unexpected Prime Video date range: {prime_flow['dateRange']!r}")
        check(len(prime_flow["resources"]) == 4 and len(prime_flow["interactions"]) == 4,
              "Prime Video batch has the wrong record counts.")
        prime_resources = {item["key"]: item for item in prime_flow["resources"]}
        check(prime_resources["video:10000000000000000000000001"]["type"] == "movie"
              and prime_resources["video:10000000000000000000000001"]["name"]
              == "Synthetic Prime Film One"
              and prime_resources["video:10000000000000000000000001"]["url"]
              == "https://www.amazon.co.uk/gp/video/detail/10000000000000000000000001",
              f"Unexpected Prime Video movie: {prime_resources['video:10000000000000000000000001']!r}")
        check(prime_resources["video:10000000000000000000000002"]["type"] == "series"
              and prime_resources["video:10000000000000000000000002"]["name"]
              == "Synthetic Prime Series - Season 1",
              f"Unexpected Prime Video series: {prime_resources['video:10000000000000000000000002']!r}")
        check(prime_resources["video:10000000000000000000000004"]["type"] == "movie",
              "Prime Video film three is not a movie.")
        prime_interactions = {item["resource"]: item for item in prime_flow["interactions"]}
        check(prime_interactions["video:10000000000000000000000001"] == {
            "resource": "video:10000000000000000000000001", "kind": "watched",
            "count": 2, "first": "2026-08-05", "last": "2026-12-31",
        }, f"Prime Video film one history is wrong: {prime_interactions['video:10000000000000000000000001']!r}")
        check(prime_interactions["video:10000000000000000000000002"] == {
            "resource": "video:10000000000000000000000002", "kind": "watched",
            "count": 5, "first": "2026-08-01", "last": "2026-12-31",
        }, f"Prime Video series history is wrong: {prime_interactions['video:10000000000000000000000002']!r}")
        check(prime_interactions["video:10000000000000000000000003"] == {
            "resource": "video:10000000000000000000000003", "kind": "watched",
            "count": 1, "first": "2026-12-30", "last": "2026-12-30",
        }, f"Prime Video film two history is wrong: {prime_interactions['video:10000000000000000000000003']!r}")
        check(prime_interactions["video:10000000000000000000000004"] == {
            "resource": "video:10000000000000000000000004", "kind": "watched",
            "count": 1, "first": "2026-08-01", "last": "2026-08-01",
        }, f"Prime Video film three history is wrong: {prime_interactions['video:10000000000000000000000004']!r}")
        print("  Prime Video fixture flow, profile confirmation and batch delivery: ok")

        # Scenario 9e: Prime Video item limit stops early with partial coverage.
        prime_limit_url = runner_url(
            browser.extension_base, fixture_base, "auto",
            flow="amazon.prime_video.watch_history.fixture",
            prime_fixture_base=amazon_base,
            fixture_item_limit=3,
        )
        extension_page.navigate(prime_limit_url)
        wait_runner_connected(extension_page)
        extension_page.eval("document.getElementById('start-button').click(); true")
        extension_page.wait(
            "document.body.dataset.runState === 'paused' && document.body.dataset.pauseKind === 'confirm_profile'",
            timeout=20,
            description="Prime Video profile confirmation pause for the limited run",
        )
        extension_page.eval("document.getElementById('resume-button').click(); true")
        extension_page.wait(
            "document.body.dataset.runState === 'partial'",
            timeout=25,
            description="partial Prime Video fixture run after the item limit",
        )
        extension_page.wait(
            "document.body.dataset.deliveryState === 'accepted'",
            timeout=15,
            description="partial Prime Video batch delivery",
        )
        check(extension_page.eval("document.body.dataset.coverageStatus") == "partial",
              "Prime Video item limit should yield partial coverage.")
        check(extension_page.eval("document.getElementById('result-resources').textContent") == "3",
              "Partial Prime Video run should keep three titles from the first page.")
        prime_stop_reason = extension_page.eval(
            "document.getElementById('result-stop-reason').textContent"
        )
        check("Stopped at the 3-item history limit" in prime_stop_reason,
              f"Prime Video partial stop reason was not shown: {prime_stop_reason!r}")
        batches = bridge.pending_batches()
        check(len(batches) == 9, f"Expected nine delivered batches, got {len(batches)}.")
        prime_partial_flow = batches[8]["batch"]["flows"][0]
        check(prime_partial_flow["flow"] == "amazon.prime_video.watch_history"
              and prime_partial_flow["status"] == "partial"
              and len(prime_partial_flow["resources"]) == 3
              and len(prime_partial_flow["interactions"]) == 3,
              "Partial Prime Video batch has the wrong flow or record counts.")
        check(prime_partial_flow["dateRange"] == {"first": "2026-12-30", "last": "2026-12-31"},
              f"Unexpected partial Prime Video date range: {prime_partial_flow['dateRange']!r}")
        check(any("Stopped at the 3-item history limit" in warning
                  for warning in prime_partial_flow["warnings"]),
              "Partial Prime Video batch is missing its item-limit warning.")
        print("  Prime Video item-limit partial export: ok")

        # Scenario 9f: Amazon standard wishlists fixture flow: two standard lists,
        # one Alexa list skipped, Load more expansion, memberships, categories and
        # delivery of a partial amazon.lists batch.
        lists_url = runner_url(
            browser.extension_base, fixture_base, "auto",
            flow="amazon.lists.fixture",
            lists_fixture_base=amazon_base,
        )
        extension_page.navigate(lists_url)
        wait_runner_connected(extension_page)
        check(extension_page.eval("document.body.dataset.selectedFlow") == "amazon.lists.fixture",
              "The Amazon lists fixture flow was not selected.")
        check("Amazon lists fixture flow" in extension_page.eval(
            "document.getElementById('flow-label').textContent"
        ), "The selected Amazon lists fixture flow label was not shown.")
        extension_page.eval("document.getElementById('start-button').click(); true")
        try:
            extension_page.wait(
                "document.body.dataset.runState === 'partial'",
                timeout=45,
                description="partial Amazon lists fixture run (Alexa list skipped)",
            )
        except SmokeFailure:
            print("  lists debug:", extension_page.eval(
                "JSON.stringify({state: document.body.dataset.runState, pause: document.body.dataset.pauseKind,"
                " message: document.getElementById('progress-message').textContent,"
                " log: Array.from(document.querySelectorAll('#log-list li')).map(li => li.textContent)})"
            ), file=sys.stderr)
            raise
        extension_page.wait(
            "document.body.dataset.deliveryState === 'accepted'",
            timeout=15,
            description="Amazon lists fixture batch delivery",
        )
        check(extension_page.eval("document.body.dataset.coverageStatus") == "partial",
              "Skipping the Alexa list should make coverage partial.")
        check(extension_page.eval("document.getElementById('pages-visited').textContent") == "3",
              "Amazon lists fixture should report three list page reads (including Load more).")
        check(extension_page.eval("document.getElementById('records-read').textContent") == "4",
              "Amazon lists fixture should report four unique products.")
        check(extension_page.eval("document.getElementById('result-resources').textContent") == "6",
              "Amazon lists coverage should report two lists and four items.")
        check(extension_page.eval("document.getElementById('result-interactions').textContent") == "0",
              "Amazon lists coverage should report no interactions.")
        lists_reason = extension_page.eval("document.getElementById('result-stop-reason').textContent")
        check("1 Alexa Shopping List link was skipped because Alexa lists are not supported." in lists_reason,
              f"Amazon lists stop reason did not mention the skipped Alexa list: {lists_reason!r}")
        browser.find_page("/hz/wishlist/ls", absent=True)
        batches = bridge.pending_batches()
        check(len(batches) == 10, f"Expected ten delivered batches, got {len(batches)}.")
        lists_batch = batches[9]["batch"]
        check(lists_batch["source"] == "amazon.co.uk", "Amazon lists batch has the wrong source.")
        check(len(lists_batch["flows"]) == 1, "Amazon lists batch should carry one flow.")
        lists_flow = lists_batch["flows"][0]
        check(lists_flow["flow"] == "amazon.lists" and lists_flow["status"] == "partial",
              "Amazon lists flow coverage is wrong.")
        check(lists_flow["dateRange"] == {"first": "2025-11-20", "last": "2026-12-30"},
              f"Unexpected Amazon lists date range: {lists_flow['dateRange']!r}")
        check(len(lists_flow["resources"]) == 6 and lists_flow["interactions"] == []
              and len(lists_flow["memberships"]) == 5,
              "Amazon lists batch has the wrong record counts.")
        list_resources = {item["key"]: item for item in lists_flow["resources"]}
        check(list_resources["list:EXAMPLELIST1"]["type"] == "productList"
              and list_resources["list:EXAMPLELIST1"]["name"] == "Synthetic Wish List"
              and list_resources["list:EXAMPLELIST1"]["url"]
              == "https://www.amazon.co.uk/hz/wishlist/ls/EXAMPLELIST1",
              f"Unexpected Amazon list resource: {list_resources['list:EXAMPLELIST1']!r}")
        check(list_resources["list:EXAMPLELIST2"]["name"] == "Synthetic Custom List",
              "Custom wishlist name was not read.")
        for key, item_type, categories in (
            ("product:B000000001", "grocery", ["Grocery", "Drinks"]),
            ("product:B000000002", "device", ["Electronics & Photo", "Headphones"]),
            ("product:B000000003", "clothing", ["Clothing", "Men's Clothing"]),
            ("product:B000000004", "household", ["Home & Kitchen", "Bedding"]),
        ):
            item = list_resources[key]
            check(item["type"] == item_type and item.get("categories") == categories,
                  f"Unexpected wishlist item category for {key}: {item!r}")
        membership_map = {
            (item["list"], item["item"]): item for item in lists_flow["memberships"]
        }
        expected_memberships = {
            ("list:EXAMPLELIST1", "product:B000000001"): {
                "list": "list:EXAMPLELIST1", "item": "product:B000000001",
                "dateAdded": "2026-12-30", "quantity": 1,
            },
            ("list:EXAMPLELIST1", "product:B000000002"): {
                "list": "list:EXAMPLELIST1", "item": "product:B000000002",
                "dateAdded": "2026-01-05", "quantity": 2,
            },
            ("list:EXAMPLELIST1", "product:B000000003"): {
                "list": "list:EXAMPLELIST1", "item": "product:B000000003",
                "dateAdded": "2025-11-20", "quantity": 1,
            },
            ("list:EXAMPLELIST2", "product:B000000002"): {
                "list": "list:EXAMPLELIST2", "item": "product:B000000002",
                "dateAdded": "2026-01-07", "quantity": 4,
            },
            ("list:EXAMPLELIST2", "product:B000000004"): {
                "list": "list:EXAMPLELIST2", "item": "product:B000000004",
                "dateAdded": "2026-02-01", "quantity": 3,
            },
        }
        check(membership_map == expected_memberships,
              f"Wishlist memberships are wrong: {membership_map!r}")
        lists_text = json.dumps(lists_batch)
        for sensitive in ("Synthetic gift note", "Priority: high", "11.99", "000-0000000-0000000"):
            check(sensitive not in lists_text,
                  f"Amazon lists batch unexpectedly contained excluded field {sensitive!r}.")
        print("  Amazon lists fixture flow, Load more, Alexa skip and memberships: ok")

        # Scenario 10: with no saved pairing, the runner does not open a working tab.
        pending_before_unpaired = len(bridge.pending_batches())
        extension_page.eval("(globalThis.browser ?? globalThis.chrome).storage.local.remove('bridgeConfig')", await_promise=True)
        extension_page.navigate(runner_url(browser.extension_base, fixture_base, "auto"))
        extension_page.wait(
            "document.getElementById('connection-pill').dataset.state === 'unpaired'",
            timeout=8,
            description="unpaired runner connection status",
        )
        extension_page.eval("document.getElementById('start-button').click(); true")
        time.sleep(0.6)
        check(extension_page.eval("document.body.dataset.runState") == "idle",
              "An unpaired run should not start.")
        check("Pair this browser" in extension_page.eval(
            "document.getElementById('progress-message').textContent"
        ), "The unpaired start did not explain that pairing is needed.")
        browser.find_page("/fixture/", absent=True)
        check(len(bridge.pending_batches()) == pending_before_unpaired,
              "An unpaired start must not send a batch to the app.")
        print("  unpaired start blocked: ok")
    finally:
        extension_page.close()


# ---------------------------------------------------------------------------
# Main


def terminate_browser_process(process, *, profile=None, firefox=False):
    if process is None:
        return
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/PID", str(process.pid), "/T", "/F"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
        )
        if firefox and profile is not None:
            # Firefox can hand off from its launcher process to a fresh process,
            # so also stop any firefox.exe carrying this temporary profile path.
            marker = str(profile).replace("'", "''")
            script = (
                "Get-CimInstance Win32_Process -Filter \"Name='firefox.exe'\" | "
                f"Where-Object {{ $_.CommandLine -like '*{marker}*' }} | "
                "ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
            )
            subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
            )
        time.sleep(0.3)
    else:
        process.terminate()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass


def _firefox_profile_prefs(marionette_port):
    uuid_map = json.dumps({FIREFOX_EXTENSION_ID: FIREFOX_EXTENSION_UUID})
    lines = [
        f'user_pref("marionette.port", {int(marionette_port)});',
        'user_pref("browser.shell.checkDefaultBrowser", false);',
        'user_pref("browser.startup.homepage_override.mstone", "ignore");',
        'user_pref("browser.aboutwelcome.enabled", false);',
        'user_pref("browser.tabs.warnOnClose", false);',
        'user_pref("datareporting.healthreport.uploadEnabled", false);',
        'user_pref("toolkit.telemetry.enabled", false);',
        f'user_pref("extensions.webextensions.uuids", {json.dumps(uuid_map)});',
    ]
    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--browser", choices=("edge", "chrome", "firefox"), default="edge")
    parser.add_argument("--executable", help="Explicit browser executable (for example Chrome for Testing).")
    parser.add_argument("--keep-open", action="store_true", help="Do not close the browser (debugging).")
    args = parser.parse_args()

    executable = browser_executable(args.browser, args.executable)
    print(f"Browser: {executable}")

    with tempfile.TemporaryDirectory(prefix="gk-extension-smoke-", ignore_cleanup_errors=True) as folder:
        folder = Path(folder)
        profile = folder / "profile"
        bridge = account_bridge.AccountBridge(folder / "account_bridge.json", port=0)
        bridge.start()
        fixture_server, fixture_base = start_fixture_server()
        netflix_server, netflix_base = start_netflix_fixture_server()
        amazon_server, amazon_base = start_amazon_fixture_server()
        process = None
        browser = None
        try:
            if args.browser == "firefox":
                profile.mkdir(parents=True, exist_ok=True)
                marionette_port = free_port()
                (profile / "user.js").write_text(
                    _firefox_profile_prefs(marionette_port), encoding="utf-8",
                )
                env = dict(os.environ)
                # Needed for Addon:Install in the temporary test profile only.
                env["MOZ_REMOTE_ALLOW_SYSTEM_ACCESS"] = "1"
                command = [
                    str(executable),
                    "--headless",
                    "--no-remote",
                    "--marionette",
                    "--profile", str(profile),
                    "about:blank",
                ]
                process = subprocess.Popen(
                    command,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    stdin=subprocess.DEVNULL,
                    env=env,
                )
                client = MarionetteClient(marionette_port, timeout=20)
                client.call("WebDriver:NewSession", {
                    "capabilities": {"alwaysMatch": {}, "firstMatch": [{}]},
                })
                installed = client.call("Addon:Install", {
                    "path": str(EXTENSION_DIR), "temporary": True,
                })
                check(
                    installed == FIREFOX_EXTENSION_ID,
                    f"Firefox installed an unexpected add-on id: {installed!r}",
                )
                browser = MarionetteBrowser(client, FIREFOX_EXTENSION_UUID)
                print("Extension loaded via Marionette temporary add-on")
            else:
                debug_port = free_port()
                # Edge still loads an unpacked extension with --load-extension. Stock
                # Google Chrome 137+ ignores that switch, but supports loading it through
                # the DevTools Extensions.loadUnpacked command when unsafe extension
                # debugging is explicitly enabled for this temporary test profile.
                load_via_cdp = args.browser == "chrome"
                command = [
                    str(executable),
                    f"--user-data-dir={profile}",
                    f"--remote-debugging-port={debug_port}",
                    "--no-first-run",
                    "--no-default-browser-check",
                    "--disable-default-apps",
                    "--disable-sync",
                    "--disable-background-networking",
                    "--headless=new",
                    "--window-size=1280,900",
                    "about:blank",
                ]
                if load_via_cdp:
                    command.insert(3, "--enable-unsafe-extension-debugging")
                else:
                    command[8:8] = [
                        f"--load-extension={EXTENSION_DIR}",
                        f"--disable-extensions-except={EXTENSION_DIR}",
                    ]
                process = subprocess.Popen(
                    command,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    stdin=subprocess.DEVNULL,
                )
                version = wait_for_debug_port(debug_port)
                if load_via_cdp:
                    browser_cdp = CDPPage(version["webSocketDebuggerUrl"], label="browser")
                    try:
                        loaded = browser_cdp.call(
                            "Extensions.loadUnpacked", {"path": str(EXTENSION_DIR)},
                        )
                    finally:
                        browser_cdp.close()
                    check(
                        loaded.get("id") == EXTENSION_ID,
                        f"Chrome loaded a different extension id: {loaded!r}",
                    )
                    print("Extension loaded via Extensions.loadUnpacked")
                browser = CDPBrowser(debug_port, EXTENSION_ID)
            print(f"Fixture server: {fixture_base}")
            print(f"Netflix fixture server: {netflix_base}")
            print(f"Amazon fixture server: {amazon_base}")
            run_scenarios(browser, fixture_base, netflix_base, amazon_base, bridge)
            print(f"PASS: {args.browser} extension smoke test")
        finally:
            if browser is not None:
                browser.close()
            bridge.stop()
            fixture_server.shutdown()
            fixture_server.server_close()
            netflix_server.shutdown()
            netflix_server.server_close()
            amazon_server.shutdown()
            amazon_server.server_close()
            if process is not None and not args.keep_open:
                terminate_browser_process(
                    process,
                    profile=profile if args.browser == "firefox" else None,
                    firefox=args.browser == "firefox",
                )

if __name__ == "__main__":
    try:
        main()
    except SmokeFailure as error:
        print(f"FAIL: {error}", file=sys.stderr)
        sys.exit(1)
