"""Opt-in loopback server. No file browsing, write routes or persistent credentials."""

from __future__ import annotations

import argparse
import errno
import os
import re
import secrets
import shutil
import sys
import threading
import time
from collections.abc import Callable, Sequence
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from typing import Any

from caseback.remote import qr
from caseback.remote.data import reader

_ASSETS = {
    "/": ("index.html", "text/html"),
    "/app.css": ("app.css", "text/css"),
    "/app.js": ("app.js", "text/javascript"),
}
_CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
    "base-uri 'none'; frame-ancestors 'none'; form-action 'none'"
)
_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"


def _serve_host(value: str) -> str:
    """Accept a Serve HTTPS origin, never arbitrary URL components in a private link."""
    match = re.fullmatch(
        rf"(?:https://)?({_LABEL}\.{_LABEL}\.ts\.net)(?::([1-9][0-9]{{0,4}}))?/?",
        value,
        re.ASCII | re.IGNORECASE,
    )
    if not match or int(match[2] or 443) > 65535:
        raise argparse.ArgumentTypeError(
            "use your own Serve address, e.g. https://mac.example.ts.net (no path)"
        )
    return match[1].lower() + (f":{match[2]}" if match[2] not in (None, "443") else "")


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(
        self, port: int, load: Callable[[], bytes], *, tailscale: str | None = None
    ) -> None:
        self.token = secrets.token_urlsafe(32)
        self.load = load
        self._lock = threading.Lock()
        self._cached = b""
        self._until = 0.0
        assets = files("caseback.remote")
        self.assets = {
            path: (assets.joinpath(file).read_bytes(), mime)
            for path, (file, mime) in _ASSETS.items()
        }
        super().__init__(("127.0.0.1", port), Handler)
        self.host = f"127.0.0.1:{self.server_port}"
        self.tailscale = tailscale
        self.origin = f"https://{tailscale}" if tailscale else f"http://{self.host}"

    def handle_error(self, request: Any, client_address: Any) -> None:
        # Dropped or reset phone tunnels must not leak tracebacks to stderr.
        pass

    def snapshot(self) -> bytes:
        # Adapters tail files incrementally. Never call them concurrently.
        with self._lock:
            if time.monotonic() >= self._until:
                self._cached = self.load()
                self._until = time.monotonic() + 1
            return self._cached


class Handler(BaseHTTPRequestHandler):
    server: Server
    timeout = 5

    def log_message(self, format: str, *args: Any) -> None:
        # Even malformed requests could contain the private link.
        pass

    def _reply(self, code: int, body: bytes = b"", mime: str = "text/plain") -> None:
        self.send_response(code)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", _CSP)
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.end_headers()
        self.wfile.write(body)

    def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
        self.close_connection = True
        self._reply(code)

    def do_GET(self) -> None:
        # Serve may preserve the external Host or rewrite it to the loopback backend.
        # Never derive the allowed origin from forwarded headers.
        hosts = self.headers.get_all("Host", [])
        origins = [o.lower() for o in self.headers.get_all("Origin", [])]
        fetch_sites = {s.lower() for s in self.headers.get_all("Sec-Fetch-Site", [])}
        # Top-level navigation to "/" (e.g. opening a QR link from Camera or Messages) may send
        # Sec-Fetch-Site: cross-site. The HTML shell carries no data; API and subresources stay
        # strictly same-origin.
        top_navigation = (
            self.path == "/"
            and [v.lower() for v in self.headers.get_all("Sec-Fetch-Mode", [])] == ["navigate"]
            and [v.lower() for v in self.headers.get_all("Sec-Fetch-Dest", [])] == ["document"]
        )
        if (
            len(hosts) != 1
            or hosts[0].lower() not in (self.server.host, self.server.tailscale)
            or origins not in ([], [self.server.origin])
            or ("cross-site" in fetch_sites and not top_navigation)
        ):
            hint = b"Open the exact link printed by caseback remote.\n" if self.path == "/" else b""
            self._reply(403, hint)
        elif self.path in self.server.assets:
            self._reply(200, *self.server.assets[self.path])
        elif self.path == "/api/snapshot":
            auth = self.headers.get_all("Authorization", [])
            if len(auth) != 1 or not secrets.compare_digest(
                auth[0].encode(), ("Bearer " + self.server.token).encode()
            ):
                self._reply(401)
                return
            try:
                data = self.server.snapshot()
            except Exception:
                self._reply(503)
                return
            self._reply(200, data, "application/json")
        else:
            self._reply(404)


def _show_link(url: str, *, phone: bool) -> None:
    print("Keep this link private. Reopen it if you refresh the page.")
    print(url, flush=True)
    if not phone or not sys.stdout.isatty():
        return
    if os.environ.get("NO_COLOR") or os.environ.get("TERM") == "dumb":
        return
    if len(url) > qr.CAPACITY:
        print("This address is too long for a terminal QR code. Open the private link above.")
        return
    if shutil.get_terminal_size().columns < qr.WIDTH:
        print(f"Widen the terminal to {qr.WIDTH} columns for a QR code on the next run.")
        return
    try:
        print(qr.terminal(url), flush=True)
    except UnicodeEncodeError:
        print("Use a UTF-8 terminal to show the QR code.")


def command(argv: Sequence[str]) -> int:
    ap = argparse.ArgumentParser(
        prog="caseback remote", description="Start the read-only dashboard on 127.0.0.1."
    )
    ap.add_argument("--demo", action="store_true", help="use only fictional data")
    ap.add_argument(
        "--phone", action="store_true", help="show a QR link for an existing SSH local forward"
    )
    ap.add_argument(
        "--tailscale",
        metavar="URL",
        type=_serve_host,
        help="show a QR link for your private Tailscale Serve HTTPS address (implies --phone)",
    )
    ap.add_argument(
        "--port", type=int, help="loopback port (default: 8765 for phone, automatic otherwise)"
    )
    args = ap.parse_args(argv)
    phone = args.phone or bool(args.tailscale)
    port = args.port if args.port is not None else (8765 if phone else 0)
    if not 0 <= port <= 65535:
        ap.error("choose a port from 0 to 65535")
    try:
        with Server(port, reader(demo=args.demo), tailscale=args.tailscale) as server:
            print("Read-only Remote" + (" · demo" if args.demo else "") + " · Ctrl-C to stop")
            if args.tailscale:
                print(f"Check that your private Serve address points to http://{server.host}")
                print("Verify the address before scanning. Caseback does not configure Tailscale.")
            elif phone:
                print("Connect your phone's SSH client to this computer before scanning.")
                print(f"Local forward: {server.host} on phone -> {server.host} on computer")
                print("Keep the tunnel open while using the dashboard.")
            _show_link(f"{server.origin}/#{server.token}", phone=phone)
            server.serve_forever()
    except KeyboardInterrupt:
        pass
    except OSError as exc:
        hint = " (try --port PORT)" if exc.errno == errno.EADDRINUSE else ""
        print(f"caseback remote: {exc}{hint}", file=sys.stderr)
        return 1
    return 0
