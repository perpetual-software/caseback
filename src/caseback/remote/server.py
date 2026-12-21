"""Opt-in loopback server. Read-only dashboard with ephemeral links or opt-in device pairing."""

from __future__ import annotations

import argparse
import datetime
import errno
import json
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
from pathlib import Path
from typing import Any

from caseback import config, send
from caseback.export import dumps
from caseback.remote import devices, qr
from caseback.remote.data import RemoteState, _safe_send_reason, reader

_COOKIE_HTTP = "caseback_remote"
_COOKIE_HTTPS = "__Host-caseback_remote"
_COOKIE_TOKEN = re.compile(r"^[A-Za-z0-9_-]{43}$")
_SESSION_ALIAS = re.compile(r"^[0-9a-f]{24}$")
_SHA256_HEX = re.compile(r"^[0-9a-f]{64}$")
_MAX_PAIR_BODY = 1024
_MAX_SEND_BODY = 16384
_MAX_APPROVAL_BODY = 2048
_ASSETS = {
    "/": ("index.html", "text/html"),
    "/app.css": ("app.css", "text/css"),
    "/app.js": ("app.js", "text/javascript"),
    "/manifest.webmanifest": ("manifest.webmanifest", "application/manifest+json"),
    "/sw.js": ("sw.js", "text/javascript"),
    "/icon-180.png": ("icon-180.png", "image/png"),
    "/icon-192.png": ("icon-192.png", "image/png"),
    "/icon-512.png": ("icon-512.png", "image/png"),
    "/icon-maskable-512.png": ("icon-maskable-512.png", "image/png"),
}
_CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
    "img-src 'self'; manifest-src 'self'; worker-src 'self'; "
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


def _extract_cookie(headers: Sequence[str], name: str) -> str | None:
    """Extract one validated cookie value across Cookie headers, ignoring unrelated cookies
    and rejecting duplicate occurrences of `name` even within the same header."""
    found: list[str] = []
    for raw in headers:
        for part in raw.split(";"):
            item = part.strip()
            if "=" not in item:
                continue
            key, val = item.split("=", 1)
            if key.strip() == name:
                found.append(val.strip())
    if len(found) != 1 or not _COOKIE_TOKEN.fullmatch(found[0]):
        return None
    return found[0]


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(
        self,
        port: int,
        load: Callable[[], bytes],
        *,
        tailscale: str | None = None,
        demo: bool = False,
        pair: bool = False,
        control: bool = False,
        load_control: Callable[[], bytes] | None = None,
        send_message: Callable[[str, str, str], send.SendResult] | None = None,
        decide_approval: Callable[[str, str, str, str], tuple[bool, str, str]] | None = None,
        device_store: Path | None = None,
        pair_ttl: float = devices.PAIR_TTL,
    ) -> None:
        self.token = secrets.token_urlsafe(32)
        self.load = load
        self.load_control = load_control
        self.send_message = send_message
        self.decide_approval = decide_approval
        self.demo = demo
        self.control = control and not demo
        self.device_store = device_store
        self.verifier = None if demo else devices.DeviceVerifier(device_store)
        self.pairing = devices.PairingSession(ttl=pair_ttl) if (pair and not demo) else None
        self._lock = threading.Lock()
        self._cached = b""
        self._until = 0.0
        self._cached_control = b""
        self._until_control = 0.0
        assets = files("caseback.remote")
        self.assets = {
            path: (assets.joinpath(file).read_bytes(), mime)
            for path, (file, mime) in _ASSETS.items()
        }
        super().__init__(("127.0.0.1", port), Handler)
        self.host = f"127.0.0.1:{self.server_port}"
        self.tailscale = tailscale
        self.origin = f"https://{tailscale}" if tailscale else f"http://{self.host}"
        self.cookie_name = _COOKIE_HTTPS if self.origin.startswith("https://") else _COOKIE_HTTP

    def handle_error(self, request: Any, client_address: Any) -> None:
        # Dropped or reset phone tunnels must not leak tracebacks to stderr.
        pass

    def invalidate_cache(self) -> None:
        with self._lock:
            self._until = 0.0
            self._until_control = 0.0

    def snapshot(self, *, interactive: bool = False) -> bytes:
        # Adapters tail files incrementally. Never call them concurrently.
        with self._lock:
            if interactive and self.control and self.load_control is not None:
                if time.monotonic() >= self._until_control:
                    self._cached_control = self.load_control()
                    self._until_control = time.monotonic() + 1
                return self._cached_control
            if time.monotonic() >= self._until:
                self._cached = self.load()
                self._until = time.monotonic() + 1
            return self._cached


class Handler(BaseHTTPRequestHandler):
    server: Server
    timeout = 5

    def log_message(self, format: str, *args: Any) -> None:
        # Even malformed requests could contain a private token or pairing code.
        pass

    def _reply(
        self,
        code: int,
        body: bytes = b"",
        mime: str = "text/plain",
        extra_headers: Sequence[tuple[str, str]] = (),
    ) -> None:
        self.send_response(code)
        content_type = mime if mime.startswith("image/") else mime + "; charset=utf-8"
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", _CSP)
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        for key, value in extra_headers:
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
        self.close_connection = True
        self._reply(code)

    def _host_ok(self) -> bool:
        # Serve may preserve the external Host or rewrite it to the loopback backend.
        # Never derive the allowed origin from forwarded headers.
        hosts = self.headers.get_all("Host", [])
        return len(hosts) == 1 and hosts[0].lower() in (self.server.host, self.server.tailscale)

    def _host_and_origin_ok(self, *, require_origin: bool = False) -> bool:
        if not self._host_ok():
            return False
        origins = [o.lower() for o in self.headers.get_all("Origin", [])]
        if require_origin:
            return origins == [self.server.origin]
        return origins in ([], [self.server.origin])

    def _auth_device(self) -> tuple[str | None, devices.PairedDevice | None]:
        """Return ('token', None) for bearer auth, ('paired', dev) for cookie, else (None, None)."""
        auth = self.headers.get_all("Authorization", [])
        if auth:
            ok = len(auth) == 1 and secrets.compare_digest(
                auth[0].encode(), ("Bearer " + self.server.token).encode()
            )
            return ("token", None) if ok else (None, None)
        if self.server.verifier is None:
            return None, None
        cookie = _extract_cookie(self.headers.get_all("Cookie", []), self.server.cookie_name)
        if cookie is None:
            return None, None
        try:
            dev = self.server.verifier.verify(cookie)
        except devices.DeviceStoreError:
            return None, None
        return ("paired", dev) if dev is not None else (None, None)

    def _auth_mode(self) -> str | None:
        return self._auth_device()[0]

    def do_GET(self) -> None:
        fetch_sites = {s.lower() for s in self.headers.get_all("Sec-Fetch-Site", [])}
        # Top-level navigation to "/" (e.g. from iOS Camera QR, Android WebAPK launcher, or
        # Messages) may send Sec-Fetch-Site: cross-site or an Origin such as null/android-app://.
        # The HTML shell carries no data; Host is still strictly enforced and all API/subresource
        # requests stay strictly same-origin.
        top_navigation = (
            self.path == "/"
            and [v.lower() for v in self.headers.get_all("Sec-Fetch-Mode", [])] == ["navigate"]
            and [v.lower() for v in self.headers.get_all("Sec-Fetch-Dest", [])] == ["document"]
        )
        api_fetch_bad = self.path.startswith("/api/") and bool(
            fetch_sites and fetch_sites != {"same-origin"}
        )
        origin_ok = self._host_ok() if top_navigation else self._host_and_origin_ok()
        if not origin_ok or api_fetch_bad or ("cross-site" in fetch_sites and not top_navigation):
            hint = b"Open the exact link printed by caseback remote.\n" if self.path == "/" else b""
            self._reply(403, hint)
        elif self.path in self.server.assets:
            self._reply(200, *self.server.assets[self.path])
        elif self.path == "/api/snapshot":
            mode = self._auth_mode()
            if mode is None:
                pairing_ready = bool(self.server.pairing and self.server.pairing.active())
                self._reply(401, dumps({"pairing": pairing_ready}).encode(), "application/json")
                return
            try:
                data = self.server.snapshot(interactive=mode == "paired")
            except Exception:
                self._reply(503)
                return
            self._reply(200, data, "application/json")
        else:
            self._reply(404)

    def _json_error(self, code: int, error: str, reason: str = "") -> None:
        payload: dict[str, Any] = {"ok": False, "error": error}
        if reason:
            payload["reason"] = reason
        self._reply(code, dumps(payload).encode(), "application/json")

    def _read_json_body(self, limit: int) -> tuple[dict[str, Any] | None, tuple[int, str] | None]:
        ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if ctype != "application/json":
            return None, (415, "invalid_type")
        raw_len = self.headers.get("Content-Length", "")
        if not (raw_len.isascii() and raw_len.isdigit()):
            return None, (400, "invalid_body")
        size = int(raw_len)
        if size > limit:
            return None, (413, "body_too_large")
        try:
            body = json.loads(self.rfile.read(size).decode("utf-8"))
        except (OSError, UnicodeDecodeError, ValueError):
            return None, (400, "invalid_json")
        if not isinstance(body, dict):
            return None, (400, "invalid_json")
        return body, None

    def _handle_pair(self) -> None:
        if self.server.pairing is None:
            self._json_error(403, "pairing_disabled")
            return
        body, err = self._read_json_body(_MAX_PAIR_BODY)
        if err is not None or body is None:
            assert err is not None
            self._json_error(*err)
            return
        code = body.get("code")
        if not isinstance(code, str):
            self._json_error(400, "missing_code")
            return
        raw_label = body.get("label")
        label = raw_label if isinstance(raw_label, str) else ""
        ok, reason = self.server.pairing.redeem(code)
        if not ok:
            self._json_error(429 if reason == "locked" else 401, reason)
            return
        try:
            dev, secret = devices.create_device(label, path=self.server.device_store)
        except (OSError, devices.DeviceStoreError):
            self._json_error(503, "store_failed")
            return
        https = self.server.origin.startswith("https://")
        attrs = [
            f"{self.server.cookie_name}={secret}",
            "HttpOnly",
            "SameSite=Strict",
            "Path=/" if https else "Path=/api/",
            f"Max-Age={devices.DEFAULT_DEVICE_TTL}",
        ]
        if https:
            attrs.append("Secure")
        self._reply(
            200,
            dumps({"ok": True, "device_id": dev.id, "label": dev.label}).encode(),
            "application/json",
            extra_headers=[("Set-Cookie", "; ".join(attrs))],
        )

    def _handle_send(self) -> None:
        if not self.server.control or self.server.send_message is None:
            self._json_error(403, "control_disabled")
            return
        if self._auth_mode() != "paired":
            self._json_error(401, "paired_device_required")
            return
        body, err = self._read_json_body(_MAX_SEND_BODY)
        if err is not None or body is None:
            assert err is not None
            self._json_error(*err)
            return
        session_id = body.get("session_id")
        instance = body.get("instance")
        message = body.get("message")
        if (
            not isinstance(session_id, str)
            or not _SESSION_ALIAS.fullmatch(session_id)
            or not isinstance(instance, str)
            or not _SESSION_ALIAS.fullmatch(instance)
            or not isinstance(message, str)
        ):
            self._json_error(400, "invalid_request")
            return
        try:
            result = self.server.send_message(session_id, instance, message)
        except Exception:
            self._json_error(503, "send_failed", "Delivery uncertain; check the terminal session.")
            return
        if result.exit_code != 0:
            uncertain = (
                result.status == "timed_out" and "nothing was sent" not in result.reason
            ) or bool(
                result.pane_id
                and any(
                    marker in result.reason
                    for marker in (
                        "typed the message",
                        "was typed",
                        "after pasting",
                        "pressed Enter",
                        "press Enter",
                        "unconfirmed",
                    )
                )
            )
            if uncertain:
                self._json_error(
                    409,
                    "delivery_uncertain",
                    "Message may already be in the terminal, but delivery wasn't confirmed. "
                    "Check the terminal session before retrying.",
                )
            else:
                self._json_error(409, "not_sent", _safe_send_reason(result.reason))
            return
        self.server.invalidate_cache()
        self._reply(
            200,
            dumps({"ok": True, "status": result.status, "message_id": result.message_id}).encode(),
            "application/json",
        )

    def _handle_approval(self) -> None:
        if not self.server.control or self.server.decide_approval is None:
            self._json_error(403, "control_disabled")
            return
        mode, dev = self._auth_device()
        if mode != "paired" or dev is None:
            self._json_error(401, "paired_device_required")
            return
        body, err = self._read_json_body(_MAX_APPROVAL_BODY)
        if err is not None or body is None:
            assert err is not None
            self._json_error(*err)
            return
        approval_id = body.get("approval_id")
        fingerprint = body.get("fingerprint")
        decision = body.get("decision")
        if (
            not isinstance(approval_id, str)
            or not _SESSION_ALIAS.fullmatch(approval_id)
            or not isinstance(fingerprint, str)
            or not _SHA256_HEX.fullmatch(fingerprint)
            or decision not in ("approved", "denied")
        ):
            self._json_error(400, "invalid_request")
            return
        try:
            ok, status, reason = self.server.decide_approval(
                approval_id, fingerprint, decision, dev.id
            )
        except Exception:
            self._json_error(503, "approval_failed", "Could not record approval decision.")
            return
        if not ok:
            code = (
                403
                if status == "control_disabled"
                else (400 if status == "invalid_request" else 409)
            )
            self._json_error(code, status, reason)
            return
        self.server.invalidate_cache()
        self._reply(200, dumps({"ok": True, "decision": status}).encode(), "application/json")

    def do_POST(self) -> None:
        if self.path not in ("/api/pair", "/api/send", "/api/approval"):
            self.send_error(501)
            return
        fetch_sites = {s.lower() for s in self.headers.get_all("Sec-Fetch-Site", [])}
        if not self._host_and_origin_ok(require_origin=True) or (
            fetch_sites and fetch_sites != {"same-origin"}
        ):
            self._json_error(403, "forbidden")
            return
        if self.path == "/api/pair":
            self._handle_pair()
        elif self.path == "/api/send":
            self._handle_send()
        else:
            self._handle_approval()


def _show_qr(url: str) -> None:
    if not sys.stdout.isatty():
        return
    if os.environ.get("NO_COLOR") or os.environ.get("TERM") == "dumb":
        return
    if len(url) > qr.CAPACITY:
        print("This address is too long for a terminal QR code. Open the link above.")
        return
    if shutil.get_terminal_size().columns < qr.WIDTH:
        print(f"Widen the terminal to {qr.WIDTH} columns for a QR code on the next run.")
        return
    try:
        print(qr.terminal(url), flush=True)
    except UnicodeEncodeError:
        print("Use a UTF-8 terminal to show the QR code.")


def _show_link(url: str, *, phone: bool) -> None:
    print("Keep this link private. Reopen it if you refresh the page.")
    print(url, flush=True)
    if phone:
        _show_qr(url)


def _fmt_ts(ts: float) -> str:
    return datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")


def _devices_command(argv: Sequence[str]) -> int:
    ap = argparse.ArgumentParser(
        prog="caseback remote devices", description="List paired Remote devices."
    )
    ap.add_argument("--json", action="store_true", help="print paired devices as JSON")
    args = ap.parse_args(argv)
    try:
        found = devices.list_devices()
    except devices.DeviceStoreError as exc:
        print(f"caseback remote devices: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(dumps({"devices": [d.to_public() for d in found]}, indent=2))
        return 0
    if not found:
        print("No paired devices. Start caseback remote --pair to pair a phone or browser.")
        return 0
    for d in found:
        print(
            f"{d.id}  {d.label:<24}  paired {_fmt_ts(d.created_at)}  "
            f"last seen {_fmt_ts(d.last_seen)}  expires {_fmt_ts(d.expires_at)}"
        )
    return 0


def _revoke_command(argv: Sequence[str]) -> int:
    ap = argparse.ArgumentParser(
        prog="caseback remote revoke", description="Revoke one or all paired Remote devices."
    )
    ap.add_argument(
        "device_id", nargs="?", help="8-character device ID from caseback remote devices"
    )
    ap.add_argument(
        "--all", action="store_true", dest="revoke_all", help="revoke all paired devices"
    )
    ap.add_argument("--json", action="store_true", help="print result as JSON")
    args = ap.parse_args(argv)
    if args.revoke_all and args.device_id:
        ap.error("pass either a device ID or --all, not both")
    if not args.revoke_all and not args.device_id:
        ap.error("pass a device ID or --all")
    try:
        if args.revoke_all:
            removed = devices.revoke_all()
            if args.json:
                print(dumps({"ok": True, "revoked": removed}, indent=2))
            else:
                unit = "device" if removed == 1 else "devices"
                print(f"Revoked {removed} paired {unit}.")
            return 0
        assert args.device_id is not None
        ok = devices.revoke_device(args.device_id)
    except devices.DeviceStoreError as exc:
        print(f"caseback remote revoke: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(dumps({"ok": ok, "device_id": args.device_id}, indent=2))
    elif ok:
        print(f"Revoked paired device {args.device_id}.")
    else:
        print(f"caseback remote revoke: unknown device {args.device_id}", file=sys.stderr)
    return 0 if ok else 1


def command(argv: Sequence[str]) -> int:
    if argv[:1] == ["devices"]:
        return _devices_command(argv[1:])
    if argv[:1] == ["revoke"]:
        return _revoke_command(argv[1:])

    ap = argparse.ArgumentParser(
        prog="caseback remote",
        description="Start the read-only dashboard on 127.0.0.1. "
        "Manage paired devices with `caseback remote devices` and `caseback remote revoke`.",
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
    ap.add_argument(
        "--pair",
        action="store_true",
        help="issue a one-time pairing code so an installed phone/browser app stays signed in",
    )
    ap.add_argument(
        "--control",
        action="store_true",
        help="opt-in interactive mode for paired devices: show replies/questions and send messages",
    )
    args = ap.parse_args(argv)
    if args.pair and args.demo:
        ap.error("--pair cannot be used with --demo")
    if args.control and args.demo:
        ap.error("--control cannot be used with --demo")
    if args.control and not config.load_config().send_enabled:
        print(
            f"caseback remote: --control requires [send] enabled = true in {config.config_path()}",
            file=sys.stderr,
        )
        return 1
    phone = args.phone or bool(args.tailscale)
    port = (
        args.port
        if args.port is not None
        else (8765 if (phone or args.pair or args.control) else 0)
    )
    if not 0 <= port <= 65535:
        ap.error("choose a port from 0 to 65535")
    try:
        state = None if args.demo else RemoteState(demo=False)
        load_fn = reader(demo=True) if state is None else state.read
        load_ctl = (
            (lambda: state.read(control=True)) if (args.control and state is not None) else None
        )
        send_fn = state.send_message if (args.control and state is not None) else None
        approve_fn = state.decide_approval if (args.control and state is not None) else None
        with Server(
            port,
            load_fn,
            tailscale=args.tailscale,
            demo=args.demo,
            pair=args.pair,
            control=args.control,
            load_control=load_ctl,
            send_message=send_fn,
            decide_approval=approve_fn,
        ) as server:
            mode_label = (
                "Interactive Remote (paired devices)"
                if args.control
                else "Read-only Remote" + (" · demo" if args.demo else "")
            )
            print(f"{mode_label} · Ctrl-C to stop")
            if args.control and not args.pair and not devices.list_devices():
                print("No paired devices yet. Add --pair once to pair your phone or browser.")
            if args.tailscale:
                print(f"Check that your private Serve address points to http://{server.host}")
                print("Verify the address before scanning. Caseback does not configure Tailscale.")
            elif phone:
                print("Connect your phone's SSH client to this computer before scanning.")
                print(f"Local forward: {server.host} on phone -> {server.host} on computer")
                print("Keep the tunnel open while using the dashboard.")
            if server.pairing is not None:
                code = server.pairing.display_code
                print(f"One-time pairing code (expires in 2m, single use): {code}")
                if not args.tailscale:
                    print(
                        "Note: loopback HTTP cookies are shared across ports on 127.0.0.1. "
                        "Prefer --tailscale for stronger HTTPS cookie isolation."
                    )
                print(
                    "Android/desktop: scan or open the link below to pair, then install the app.\n"
                    "iOS Safari: add the URL to your Home Screen first, then enter the code there."
                )
                pair_url = f"{server.origin}/#pair={code}"
                print(pair_url, flush=True)
                if phone:
                    _show_qr(pair_url)
            elif args.control:
                print(f"Paired devices (interactive): {server.origin}/")
                print("Read-only ephemeral link (keep private; reopen if refreshed):")
                _show_link(f"{server.origin}/#{server.token}", phone=phone)
            else:
                _show_link(f"{server.origin}/#{server.token}", phone=phone)
            server.serve_forever()
    except KeyboardInterrupt:
        pass
    except OSError as exc:
        hint = " (try --port PORT)" if exc.errno == errno.EADDRINUSE else ""
        print(f"caseback remote: {exc}{hint}", file=sys.stderr)
        return 1
    return 0
