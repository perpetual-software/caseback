"""The browser dashboard sees only the small, read-only projection."""

from __future__ import annotations

import hashlib
import json
import re
import socket
import struct
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from http.client import HTTPConnection
from importlib.resources import files
from pathlib import Path

import pytest

from caseback import cli, tasks, teams
from caseback.agents import registry
from caseback.agents.base import AgentOptions
from caseback.agents.claude.agent import ClaudeCode
from caseback.model import Activity, Session, Snapshot, Status
from caseback.remote import data, devices, qr, server
from caseback.ui.tmux import Tmux

from conftest import NOW, FakeClaude, prompt


@contextmanager
def dashboard(
    tailscale: str | None = None,
    *,
    demo: bool = True,
    pair: bool = False,
    device_store: Path | None = None,
    pair_ttl: float = devices.PAIR_TTL,
) -> Iterator[server.Server]:
    with server.Server(
        0,
        data.reader(demo=True),
        tailscale=tailscale,
        demo=demo,
        pair=pair,
        device_store=device_store,
        pair_ttl=pair_ttl,
    ) as app:
        worker = threading.Thread(target=app.serve_forever, args=(0.01,), daemon=True)
        worker.start()
        try:
            yield app
        finally:
            app.shutdown()
            worker.join(2)


@pytest.fixture
def running() -> Iterator[server.Server]:
    with dashboard() as app:
        yield app


def request(
    app: server.Server, path: str = "/api/snapshot", method: str = "GET", **headers: str
) -> tuple[int, bytes]:
    conn = HTTPConnection("127.0.0.1", app.server_port, timeout=3)
    try:
        conn.request(method, path, headers=headers)
        response = conn.getresponse()
        assert response.getheader("Cache-Control") == "no-store"
        assert "frame-ancestors 'none'" in str(response.getheader("Content-Security-Policy"))
        assert response.getheader("Access-Control-Allow-Origin") is None
        return response.status, response.read()
    finally:
        conn.close()


def test_assets_have_no_credentials_and_only_authenticated_reads_load_data(
    running: server.Server, capsys: pytest.CaptureFixture[str]
) -> None:
    assert running.server_address[0] == "127.0.0.1"
    for path in ["/", "/app.js", "/app.css"]:
        code, body = request(running, path)
        assert code == 200
        assert body
        assert running.token.encode() not in body
    token = "Bearer " + running.token
    assert request(running)[0] == 401
    assert request(running, Authorization="Bearer wrong")[0] == 401
    assert request(running, Host="example.invalid", Authorization=token)[0] == 403
    code_403, body_403 = request(running, "/", Host="example.invalid")
    assert code_403 == 403
    assert b"caseback remote" in body_403
    assert running.token.encode() not in body_403
    assert request(running, Origin="https://example.invalid", Authorization=token)[0] == 403
    assert request(running, **{"Sec-Fetch-Site": "cross-site"}, Authorization=token)[0] == 403
    # Top-level navigation to "/" (e.g. from iOS Camera QR or Messages) is allowed, but iframes
    # and cross-site subresource/API requests remain blocked.
    nav = {
        "Sec-Fetch-Site": "cross-site",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Dest": "document",
    }
    assert request(running, "/", **nav)[0] == 200
    assert (
        request(running, "/", Origin="android-app://org.chromium.webapk.example", **nav)[0] == 200
    )
    assert request(running, "/", Origin="null", **nav)[0] == 200
    assert request(running, "/app.js", **nav)[0] == 403
    assert request(running, "/api/snapshot", Authorization=token, **nav)[0] == 403
    assert (
        request(
            running,
            "/api/snapshot",
            Authorization=token,
            Origin="android-app://org.chromium.webapk.example",
        )[0]
        == 403
    )
    assert (
        request(
            running,
            "/",
            **{
                "Sec-Fetch-Site": "cross-site",
                "Sec-Fetch-Mode": "navigate",
                "Sec-Fetch-Dest": "iframe",
            },
        )[0]
        == 403
    )
    assert request(running, "/api/snapshot?token=" + running.token)[0] == 404
    assert request(running, "/../server.py")[0] == 404
    assert request(running, method="POST", Authorization=token)[0] == 501
    assert request(running, "/", method="HEAD")[0] == 501
    assert not running._cached
    code, body = request(running, Authorization=token)
    assert code == 200
    demo = json.loads(body)
    assert demo["demo"]
    assert len(demo["sessions"]) == 6
    assert len(demo["limits"]) == 3
    assert demo["teams"][0]["tasks"][-1]["after"] == [3, 4]
    assert running.token not in capsys.readouterr().err


def test_remote_read_error_does_not_disclose_the_exception(running: server.Server) -> None:
    def broken() -> bytes:
        raise OSError("Private folder name")

    running.load = broken
    assert request(running, Authorization="Bearer " + running.token) == (503, b"")


def test_demo_never_opens_providers_or_team_state(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(registry, "load", lambda **kw: pytest.fail("provider lookup"))
    monkeypatch.setattr(teams, "pending_approvals", lambda **kw: pytest.fail("team lookup"))
    assert json.loads(data.reader(demo=True)())["demo"]


def test_live_reader_tracks_provider_changes_without_sending_prompts(
    fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    def load(options: AgentOptions) -> registry.Loaded:
        assert not options.usage_commands
        agent = ClaudeCode(options, root=fake_claude.root, is_alive=fake_claude.is_alive)
        return registry.Loaded(agents=[agent], problems={})

    monkeypatch.setattr(registry, "load", load)
    read = data.reader(demo=False)
    folder = str(fake_claude.root / "work")
    fake_claude.session(41, "hidden-id", folder, status="busy")
    fake_claude.transcript(folder, "hidden-id", [prompt("hidden prompt")])
    raw = read()
    assert b"hidden" not in raw
    [before] = json.loads(raw)["sessions"]
    assert before["state"] == "busy"
    fake_claude.session(41, "hidden-id", folder, status="waiting", waitingFor="permission prompt")
    [after] = json.loads(read())["sessions"]
    assert before["id"] == after["id"]
    assert after["state"] == "waiting"
    assert after["reason"] == "permission"


def test_board_is_read_only_and_payload_omits_transcript_and_identifiers(tmp_path: Path) -> None:
    folder = str(tmp_path / "project")
    session = Session(
        "codex",
        "Codex CLI",
        "private-id",
        123,
        folder,
        Status.BUSY,
        "private raw",
        True,
        NOW - 10,
        NOW,
        title="private title",
        activity=Activity(last_action="private command", last_prompt="private prompt"),
    )
    snap = Snapshot(NOW, [session], problems={"codex": "private error"})
    team = teams.create_team(
        project_cwd=folder,
        strategy="balanced",
        lead=teams.LeadRecord("", "%1", "tty1", 123, NOW, session.key, "codex"),
    )
    path = tasks.board_path(folder)
    tasks.add(path, "private work", role="explore", read_only=True, worktree=False, after=[])
    tasks.add(path, "private followup", role="code", read_only=False, worktree=True, after=[1])
    teams.create_approval(
        team_id=team.team_id,
        member_id="developer-1",
        role="code",
        agent="claude",
        agent_name="Claude Code",
        model="",
        effort="",
        read_only=False,
        cwd=folder,
        worktree_path="private checkout",
        branch="private branch",
        prompt="private request",
        reason="private reason",
        now=NOW,
    )
    original = path.read_bytes()
    links = {session.key: team.team_id}
    payload = data.snapshot(snap, salt=b"first", demo=False, links=links)
    for secret in [b"private", team.team_id.encode(), str(tmp_path).encode()]:
        assert secret not in payload
    result = json.loads(payload)
    assert result["partial"]
    [board] = result["teams"]
    assert board["lead"] == "Codex CLI"
    assert board["members"] == 0
    assert board["tasks"][1]["state"] == "blocked"
    assert board["requests"] == [{"role": "code", "provider": "Claude Code", "read_only": False}]
    assert board["id"] == result["sessions"][0]["team"]
    assert path.read_bytes() == original
    assert len(teams.pending_approvals(now=NOW)) == 1
    assert payload == data.snapshot(snap, salt=b"first", demo=False, links=links)
    assert payload != data.snapshot(snap, salt=b"second", demo=False, links=links)


@pytest.mark.parametrize("flags", [["--port", "65536"], ["--port", "-1"], ["--host", "0.0.0.0"]])
def test_remote_has_no_public_bind_option(flags: list[str]) -> None:
    with pytest.raises(SystemExit) as error:
        cli.main(["remote", *flags])
    assert error.value.code == 2


@pytest.mark.parametrize(
    "value",
    [
        "http://mac.home.ts.net",
        "https://example.com",
        "mac.home.ts.net.evil.example",
        "https://attacker@mac.home.ts.net",
        "mac.home.ts.net/path",
        "mac.home.ts.net?query",
        "mac.home.ts.net#token",
        "mac.home.ts.net:65536",
        "mac.home.ts.net:0",
        "mac.home.ts.net\n",
        "-mac.home.ts.net",
        "*.home.ts.net",
        "https://127.0.0.1",
    ],
)
def test_serve_only_accepts_tailnet_https_addresses(value: str) -> None:
    with pytest.raises(SystemExit) as error:
        server.command(["--demo", "--tailscale", value])
    assert error.value.code == 2


def test_serve_is_opt_in_and_requires_the_same_private_token(running: server.Server) -> None:
    name = "mac.home.ts.net:8443"
    assert request(running, "/", Host=name)[0] == 403
    assert server._serve_host("https://MAC.home.ts.net:443/") == "mac.home.ts.net"
    assert server._serve_host(name) == name
    with dashboard(name) as app:
        assert app.server_address[0] == "127.0.0.1"
        assert app.origin == "https://" + name
        assert request(app, "/", Host=name)[0] == 200
        assert request(app, Host=name)[0] == 401
        assert request(app, Host=name, Authorization="Bearer " + running.token)[0] == 401
        token = "Bearer " + app.token
        assert request(app, Host=name, Origin="http://" + name, Authorization=token)[0] == 403
        assert request(app, Host="other.home.ts.net", Authorization=token)[0] == 403
        spoof = {"X-Forwarded-Host": name, "Tailscale-User-Login": "example"}
        assert request(app, Host="example.org", Authorization=token, **spoof)[0] == 403
        assert request(app, Host=name, **spoof)[0] == 401
        for host in [name, app.host]:
            assert request(app, Host=host, Origin=app.origin, Authorization=token)[0] == 200


def test_terminal_qr() -> None:
    # Independently decoded with Apple Core Image from the printed half-blocks.
    url = "https://mac.example.ts.net/#0123456789abcdefghijklmnopqrstuvwxyzABCDEFG"
    cells = bytes(bit for row in qr.matrix(url) for bit in row)
    assert hashlib.sha256(cells).hexdigest() == (
        "5bb76b547d6b3fc37a824e176f789913624c66437df523fcde1601294d705ab6"
    )
    lines = qr.terminal(url).splitlines()
    assert len(lines) == 23
    assert all(
        line.startswith("\033[48;5;231m    ") and line.endswith("    \033[0m") for line in lines
    )
    assert "█" not in "\n".join(lines)  # solid black uses background fill, not foreground block
    assert qr.terminal("x" * qr.CAPACITY)
    with pytest.raises(ValueError, match="too long"):
        qr.terminal("x" * (qr.CAPACITY + 1))


@pytest.mark.parametrize(
    ("flags", "prefix", "hint"),
    [
        (["--phone"], "http://127.0.0.1:8765", "Local forward"),
        (["--tailscale", "https://mac.home.ts.net/"], "https://mac.home.ts.net", "private Serve"),
    ],
)
def test_phone_link(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    flags: list[str],
    prefix: str,
    hint: str,
) -> None:
    # Leave the user's fixed port alone while checking the requested port.
    def bind(app: server.Server) -> None:
        assert app.server_address == ("127.0.0.1", 8765)
        app.server_port = 8765

    monkeypatch.setattr(server.Server, "server_bind", bind)
    monkeypatch.setattr(server.Server, "server_activate", lambda self: None)
    monkeypatch.setattr(server.Server, "serve_forever", lambda self: None)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("TERM", "xterm")
    monkeypatch.setenv("COLUMNS", "80")
    assert cli.main(["remote", "--demo", *flags]) == 0
    output = capsys.readouterr().out
    assert hint in output
    [url] = [line for line in output.splitlines() if line.startswith(prefix + "/#")]
    assert len(url.split("#")[1]) == 43
    assert qr.terminal(url) in output


def test_link_fallback(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    url = "http://127.0.0.1:8765/#token"
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("TERM", "xterm")
    monkeypatch.setenv("COLUMNS", "40")
    server._show_link(url, phone=True)
    output = capsys.readouterr().out
    assert url in output
    assert "Widen" in output
    assert "\033" not in output
    server._show_link(url + "x" * qr.CAPACITY, phone=True)
    assert "too long" in capsys.readouterr().out
    monkeypatch.setenv("COLUMNS", "80")
    monkeypatch.setattr(sys.stdout, "isatty", lambda: False)
    server._show_link(url, phone=True)
    assert "\033" not in capsys.readouterr().out


def test_duplicate_host_and_auth_and_case_insensitive_serve_host(running: server.Server) -> None:
    def raw_send(port: int, payload: bytes) -> bytes:
        with socket.create_connection(("127.0.0.1", port), timeout=3) as sock:
            sock.sendall(payload)
            return sock.recv(4096)

    dup_host = (
        f"GET / HTTP/1.1\r\nHost: {running.host}\r\nHost: evil.invalid\r\nConnection: close\r\n\r\n"
    ).encode()
    assert raw_send(running.server_port, dup_host).startswith(b"HTTP/1.0 403")
    dup_auth = (
        f"GET /api/snapshot HTTP/1.1\r\nHost: {running.host}\r\n"
        f"Authorization: Bearer {running.token}\r\nAuthorization: Bearer other\r\n"
        "Connection: close\r\n\r\n"
    ).encode()
    assert raw_send(running.server_port, dup_auth).startswith(b"HTTP/1.0 401")

    with dashboard("mac.home.ts.net:8443") as app:
        token = "Bearer " + app.token
        assert request(app, Host="MAC.HOME.TS.NET:8443", Authorization=token)[0] == 200


def test_handle_error_stays_quiet_on_reset_socket(
    running: server.Server, capsys: pytest.CaptureFixture[str]
) -> None:
    with socket.create_connection(("127.0.0.1", running.server_port), timeout=3) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        sock.sendall(b"GET / ")
    # Follow up with a valid request to ensure the server is healthy and stderr stayed silent.
    assert request(running, "/")[0] == 200
    assert capsys.readouterr().err == ""


def test_snapshot_cache_and_load_failure_does_not_poison_cache(running: server.Server) -> None:
    calls = 0
    fail = True

    def flaky() -> bytes:
        nonlocal calls
        calls += 1
        if fail:
            raise OSError("transient")
        return f'{{"calls": {calls}}}'.encode()

    running.load = flaky
    token = "Bearer " + running.token
    assert request(running, Authorization=token) == (503, b"")
    fail = False
    code1, body1 = request(running, Authorization=token)
    code2, body2 = request(running, Authorization=token)
    assert code1 == code2 == 200
    assert body1 == body2 == b'{"calls": 2}'


def test_board_read_error_sets_partial_drops_exited_and_counts_unbound_lead(
    tmp_path: Path,
) -> None:
    folder = str(tmp_path / "app")
    alive = Session("claude", "Claude Code", "live-1", 10, folder, Status.BUSY, "", True, NOW, NOW)
    dead = Session("codex", "Codex CLI", "dead-1", 11, folder, Status.EXITED, "", False, NOW, NOW)
    snap = Snapshot(NOW, [alive, dead])
    team = teams.create_team(
        project_cwd=folder,
        strategy="balanced",
        lead=teams.LeadRecord("", "%1", "tty1", 10, NOW, "", "claude"),
    )
    # Break the board file so tasks.read raises BoardError -> partial = True.
    board = tasks.board_path(folder)
    board.parent.mkdir(parents=True, exist_ok=True)
    board.write_bytes(b"not a sqlite file")
    payload = json.loads(
        data.snapshot(snap, salt=b"k", demo=False, links={alive.key: team.team_id})
    )
    assert payload["partial"] is True
    assert len(payload["sessions"]) == 1
    assert payload["teams"] == []

    # Valid board with unbound lead must not count lead as a teammate.
    board.unlink()
    payload2 = json.loads(
        data.snapshot(
            Snapshot(NOW, [alive]), salt=b"k", demo=False, links={alive.key: team.team_id}
        )
    )
    assert payload2["teams"][0]["lead"] == "Claude Code"
    assert payload2["teams"][0]["members"] == 0


def test_tmux_without_tty_never_writes_mark() -> None:
    commands: list[list[str]] = []

    def fake_run(args: list[str]) -> str | None:
        commands.append(args)
        if args[:1] == ["list-panes"]:
            return "%1\t$0\t@0\t\t0\tmain\t\t\t\t"
        return ""

    tmux = Tmux(tty=None, run=fake_run, ttys=lambda pids: {})
    tmux.refresh([])
    assert tmux.own is None
    assert all(cmd[0].startswith("list-") for cmd in commands)


def test_port_in_use_prints_single_error_with_port_hint(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as occupied:
        occupied.bind(("127.0.0.1", 0))
        occupied.listen(1)
        port = occupied.getsockname()[1]
        assert server.command(["--demo", "--port", str(port)]) == 1
    err = capsys.readouterr().err
    assert "--port" in err
    assert "Traceback" not in err


def test_remote_assets_packaged_and_csp_safe() -> None:
    pkg = files("caseback.remote")
    html = pkg.joinpath("index.html").read_text(encoding="utf-8")
    js = pkg.joinpath("app.js").read_text(encoding="utf-8")
    css = pkg.joinpath("app.css").read_text(encoding="utf-8")
    sw = pkg.joinpath("sw.js").read_text(encoding="utf-8")
    manifest = json.loads(pkg.joinpath("manifest.webmanifest").read_text(encoding="utf-8"))
    assert html
    assert js
    assert css
    assert sw
    assert manifest["display"] == "standalone"
    assert manifest["start_url"] == "/"
    assert "/api/" in sw  # explicitly skips /api/* caching
    for icon in manifest["icons"]:
        name = icon["src"].lstrip("/")
        assert pkg.joinpath(name).read_bytes().startswith(b"\x89PNG")
    assert pkg.joinpath("icon-180.png").read_bytes().startswith(b"\x89PNG")
    assert not re.search(r"<script[^>]*>[^<]+</script>", html, re.IGNORECASE)
    assert "<style" not in html.lower()
    for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", "eval(", "new Function"):
        assert sink not in js
        assert sink not in sw


def test_pwa_manifest_icons_and_service_worker_served_cleanly(running: server.Server) -> None:
    for path in (
        "/manifest.webmanifest",
        "/sw.js",
        "/icon-180.png",
        "/icon-192.png",
        "/icon-512.png",
        "/icon-maskable-512.png",
    ):
        conn = HTTPConnection("127.0.0.1", running.server_port, timeout=3)
        try:
            conn.request("GET", path)
            resp = conn.getresponse()
            body = resp.read()
            assert resp.status == 200
            assert body
            if path.endswith(".png"):
                assert resp.getheader("Content-Type") == "image/png"
                assert body.startswith(b"\x89PNG")
            assert "worker-src 'self'" in str(resp.getheader("Content-Security-Policy"))
            assert "manifest-src 'self'" in str(resp.getheader("Content-Security-Policy"))
        finally:
            conn.close()


def test_device_store_hashes_secrets_rejects_symlinks_and_revokes(tmp_path: Path) -> None:
    store = tmp_path / "remote-devices.json"
    dev, secret = devices.create_device("Pixel 9", path=store, ttl=3600, now=NOW)
    assert secret not in store.read_text(encoding="utf-8")
    assert len(devices.list_devices(store, now=NOW)) == 1

    verifier = devices.DeviceVerifier(store)
    matched = verifier.verify(secret, now=NOW + 10)
    assert matched is not None
    assert matched.id == dev.id
    assert verifier.verify("wrong-secret", now=NOW + 10) is None
    assert verifier.verify(secret, now=NOW + 4000) is None  # expired

    # Live revoke is picked up immediately by an existing DeviceVerifier.
    assert devices.revoke_device(dev.id, path=store) is True
    assert devices.revoke_device(dev.id, path=store) is False
    assert verifier.verify(secret, now=NOW + 20) is None

    # Refuses symlinks.
    link = tmp_path / "linked.json"
    link.symlink_to(store)
    with pytest.raises(devices.DeviceStoreError):
        devices.create_device("Evil", path=link)


def test_pairing_session_single_use_expiry_and_lockout() -> None:
    s1 = devices.PairingSession(ttl=60.0, max_attempts=5, now=100.0)
    assert s1.active(now=100.0)
    assert s1.redeem("WRONG", now=101.0) == (False, "invalid")
    assert s1.redeem(s1.display_code.lower().replace("-", " "), now=102.0) == (True, "ok")
    assert not s1.active(now=102.0)
    assert s1.redeem(s1.display_code, now=103.0) == (False, "used")

    s2 = devices.PairingSession(ttl=10.0, max_attempts=3, now=100.0)
    assert s2.redeem(s2.display_code, now=111.0) == (False, "expired")

    s3 = devices.PairingSession(ttl=60.0, max_attempts=2, now=100.0)
    assert s3.redeem("AAAAAAAA", now=101.0) == (False, "invalid")
    assert s3.redeem("BBBBBBBB", now=102.0) == (False, "locked")
    assert s3.redeem(s3.display_code, now=103.0) == (False, "locked")


def _post_pair(
    app: server.Server,
    payload: bytes,
    *,
    content_type: str = "application/json",
    host: str | None = None,
    origin: str | None = None,
    fetch_site: str = "same-origin",
) -> tuple[int, dict[str, str], bytes]:
    conn = HTTPConnection("127.0.0.1", app.server_port, timeout=3)
    headers = {"Content-Type": content_type, "Sec-Fetch-Site": fetch_site}
    if host is not None:
        headers["Host"] = host
    if origin is not None:
        headers["Origin"] = origin
    try:
        conn.request("POST", "/api/pair", body=payload, headers=headers)
        resp = conn.getresponse()
        return resp.status, dict(resp.getheaders()), resp.read()
    finally:
        conn.close()


def test_pair_endpoint_cookie_auth_restart_persistence_and_live_revocation(tmp_path: Path) -> None:
    store = tmp_path / "remote-devices.json"
    name = "mac.home.ts.net:8443"

    # Pairing disabled without --pair.
    with dashboard(name, demo=False, pair=False, device_store=store) as app:
        code, _, body = _post_pair(app, b'{"code":"AAAA-BBBB"}', host=name, origin=app.origin)
        assert code == 403
        assert json.loads(body)["error"] == "pairing_disabled"
        # 401 snapshot response reports pairing: false.
        s_code, s_body = request(app, Host=name)
        assert s_code == 401
        assert json.loads(s_body) == {"pairing": False}

    # Pairing enabled with --pair over HTTPS Tailscale Serve.
    with dashboard(name, demo=False, pair=True, device_store=store) as app:
        assert app.pairing is not None
        s_code, s_body = request(app, Host=name)
        assert s_code == 401
        assert json.loads(s_body) == {"pairing": True}

        # CSRF & header guards.
        assert _post_pair(app, b'{"code":"X"}', host=name, origin=None)[0] == 403
        assert _post_pair(app, b'{"code":"X"}', host=name, origin="https://evil.invalid")[0] == 403
        assert (
            _post_pair(app, b'{"code":"X"}', host=name, origin=app.origin, fetch_site="cross-site")[
                0
            ]
            == 403
        )
        assert (
            _post_pair(
                app, b'{"code":"X"}', content_type="text/plain", host=name, origin=app.origin
            )[0]
            == 415
        )
        assert _post_pair(app, b"x" * 2048, host=name, origin=app.origin)[0] == 413

        # Wrong code -> 401.
        bad_code, _, bad_body = _post_pair(
            app, b'{"code":"ZZZZ-ZZZZ"}', host=name, origin=app.origin
        )
        assert bad_code == 401
        assert json.loads(bad_body)["error"] == "invalid"

        # Valid code -> 200 with HttpOnly; SameSite=Strict; Secure cookie and no secret in body.
        good_payload = json.dumps({"code": app.pairing.display_code, "label": "Android"}).encode()
        ok_code, hdrs, ok_body = _post_pair(app, good_payload, host=name, origin=app.origin)
        assert ok_code == 200
        parsed = json.loads(ok_body)
        assert parsed["ok"] is True
        device_id = parsed["device_id"]
        set_cookie = hdrs.get("Set-Cookie", "")
        assert set_cookie.startswith("__Host-caseback_remote=")
        assert "HttpOnly" in set_cookie
        assert "SameSite=Strict" in set_cookie
        assert "Path=/" in set_cookie
        assert "Secure" in set_cookie
        cookie_pair = set_cookie.split(";", 1)[0]
        raw_secret = cookie_pair.split("=", 1)[1]
        assert raw_secret not in ok_body.decode()
        assert raw_secret not in store.read_text(encoding="utf-8")

        # Single-use replay rejected.
        replay_code, _, replay_body = _post_pair(app, good_payload, host=name, origin=app.origin)
        assert replay_code == 401
        assert json.loads(replay_body)["error"] == "used"

        # Cookie authenticates /api/snapshot with same-origin, ignores unrelated malformed cookies,
        # rejects duplicate cookies in one header, and rejects Sec-Fetch-Site: same-site.
        assert request(app, Host=name, Origin=app.origin, Cookie=cookie_pair)[0] == 200
        assert (
            request(
                app,
                Host=name,
                Origin=app.origin,
                Cookie=f"a@b=1; junk; {cookie_pair}; other=ok",
            )[0]
            == 200
        )
        assert (
            request(
                app,
                Host=name,
                Origin=app.origin,
                Cookie=f"{cookie_pair}; __Host-caseback_remote=wrong",
            )[0]
            == 401
        )
        assert (
            request(
                app,
                Host=name,
                Cookie=cookie_pair,
                **{"Sec-Fetch-Site": "same-site"},
            )[0]
            == 403
        )
        assert request(app, Host="evil.invalid", Cookie=cookie_pair)[0] == 403
        assert request(app, Host=name, Origin="https://evil.invalid", Cookie=cookie_pair)[0] == 403

    # Survives server restart (brand-new Server instance without --pair) and revokes live.
    with dashboard(name, demo=False, pair=False, device_store=store) as restarted:
        assert request(restarted, Host=name, Origin=restarted.origin, Cookie=cookie_pair)[0] == 200
        assert devices.revoke_device(device_id, path=store) is True
        assert request(restarted, Host=name, Origin=restarted.origin, Cookie=cookie_pair)[0] == 401


def test_pair_disallowed_with_demo_and_devices_revoke_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as err:
        server.command(["--demo", "--pair"])
    assert err.value.code == 2

    store = tmp_path / "remote-devices.json"
    monkeypatch.setattr(devices, "store_path", lambda: store)
    assert server.command(["devices"]) == 0
    assert "No paired devices" in capsys.readouterr().out

    dev1, _ = devices.create_device("Pixel", path=store, now=NOW)
    dev2, _ = devices.create_device("iPhone", path=store, now=NOW)
    assert server.command(["devices", "--json"]) == 0
    listed = json.loads(capsys.readouterr().out)["devices"]
    assert [d["id"] for d in listed] == [dev1.id, dev2.id]

    assert server.command(["revoke", dev1.id, "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"ok": True, "device_id": dev1.id}
    assert server.command(["revoke", "deadbeef"]) == 1
    capsys.readouterr()

    assert server.command(["revoke", "--all", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"ok": True, "revoked": 1}
    assert devices.list_devices(store, now=NOW) == []


def test_pair_http_loopback_cookie_lockout_expiry_non_ascii_and_concurrency(
    tmp_path: Path,
) -> None:
    store = tmp_path / "remote-devices.json"

    # Over loopback HTTP, cookie omits Secure and uses Path=/api/.
    with dashboard(None, demo=False, pair=True, device_store=store) as app:
        assert app.pairing is not None
        # Non-ASCII code returns 401 cleanly (no dropped connection).
        na_code, _, _ = _post_pair(
            app, '{"code":"٣٣٣٣-ßßßß"}'.encode(), host=app.host, origin=app.origin
        )
        assert na_code == 401
        # Non-ASCII Content-Length returns 400 cleanly.
        with socket.create_connection(("127.0.0.1", app.server_port), timeout=3) as sock:
            raw_req = (
                f"POST /api/pair HTTP/1.1\r\nHost: {app.host}\r\nOrigin: {app.origin}\r\n"
                "Content-Type: application/json\r\nContent-Length: ²\r\nConnection: close\r\n\r\n"
            ).encode()
            sock.sendall(raw_req)
            assert sock.recv(4096).startswith(b"HTTP/1.0 400")

        good = json.dumps({"code": app.pairing.display_code, "label": "Local"}).encode()
        code, hdrs, _ = _post_pair(app, good, host=app.host, origin=app.origin)
        assert code == 200
        sc = hdrs.get("Set-Cookie", "")
        assert sc.startswith("caseback_remote=")
        assert "Secure" not in sc
        assert "Path=/api/" in sc

    # 429 lockout after 5 wrong attempts over HTTP.
    with dashboard(None, demo=False, pair=True, device_store=store) as app:
        for i in range(5):
            st, _, body = _post_pair(app, b'{"code":"ZZZZ-ZZZZ"}', host=app.host, origin=app.origin)
            assert st == (429 if i == 4 else 401)
            assert json.loads(body)["error"] == ("locked" if i == 4 else "invalid")

    # Symlinked store under a running verifier fails closed with 401 (no dropped socket).
    with dashboard(None, demo=False, pair=False, device_store=store) as app:
        target = tmp_path / "other.json"
        target.write_text("{}")
        store.unlink()
        store.symlink_to(target)
        assert request(app, Cookie="caseback_remote=" + "A" * 43)[0] == 401

    # Concurrent redeem allows at most one winner.
    session = devices.PairingSession(ttl=60.0, max_attempts=10)
    results: list[bool] = []
    barrier = threading.Barrier(6)

    def worker() -> None:
        barrier.wait()
        ok, _ = session.redeem(session.display_code)
        results.append(ok)

    threads = [threading.Thread(target=worker) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(2)
    assert results.count(True) == 1


def test_device_store_permissions_corrupt_and_sw_navigation_guard(tmp_path: Path) -> None:
    store_dir = tmp_path / "state" / "caseback"
    store = store_dir / "remote-devices.json"
    dev, secret = devices.create_device("Phone\x1b[31m\nBad", path=store, now=NOW)
    assert "\x1b" not in dev.label
    assert "\n" not in dev.label
    assert (store.stat().st_mode & 0o777) == 0o600
    assert (store_dir.stat().st_mode & 0o777) == 0o700

    # Group/world-readable store is rejected on read.
    store.chmod(0o644)
    with pytest.raises(devices.DeviceStoreError, match="permissive"):
        devices.list_devices(store, now=NOW)
    store.chmod(0o600)
    assert devices.DeviceVerifier(store).verify(secret, now=NOW + 1) is not None

    # Corrupt store fails closed.
    store.write_text("{not valid json")
    assert devices.list_devices(store, now=NOW) == []

    # Service worker guards both /api/ exclusion and navigation cache key.
    sw = files("caseback.remote").joinpath("sw.js").read_text(encoding="utf-8")
    assert "if (url.pathname.startsWith('/api/')) return;" in sw
    assert "url.pathname === '/'" in sw
    assert "Response.error()" in sw


def _post_json(
    app: server.Server,
    path: str,
    payload: bytes,
    *,
    content_type: str = "application/json",
    host: str | None = None,
    origin: str | None = None,
    fetch_site: str = "same-origin",
    cookie: str | None = None,
    auth: str | None = None,
) -> tuple[int, dict[str, str], bytes]:
    conn = HTTPConnection("127.0.0.1", app.server_port, timeout=3)
    headers: dict[str, str] = {"Content-Type": content_type, "Sec-Fetch-Site": fetch_site}
    if host is not None:
        headers["Host"] = host
    if origin is not None:
        headers["Origin"] = origin
    if cookie is not None:
        headers["Cookie"] = cookie
    if auth is not None:
        headers["Authorization"] = auth
    try:
        conn.request("POST", path, body=payload, headers=headers)
        resp = conn.getresponse()
        return resp.status, dict(resp.getheaders()), resp.read()
    finally:
        conn.close()


def test_control_cli_guards(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from caseback import config

    with pytest.raises(SystemExit) as err:
        server.command(["--demo", "--control"])
    assert err.value.code == 2

    monkeypatch.setattr(config, "load_config", lambda: config.RoutingConfig(send_enabled=False))
    assert server.command(["--control"]) == 1
    assert "[send] enabled = true" in capsys.readouterr().err


def test_control_mode_gates_details_and_send_to_paired_devices_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from caseback import config, send
    from caseback.model import WaitReason

    monkeypatch.setattr(config, "load_config", lambda: config.RoutingConfig(send_enabled=True))
    send_enabled_flag = True
    monkeypatch.setattr(
        config, "load_config", lambda: config.RoutingConfig(send_enabled=send_enabled_flag)
    )
    folder = str(tmp_path / "app")
    live_session = Session(
        "claude",
        "Claude Code",
        "secret-raw-id",
        777,
        folder,
        Status.IDLE,
        "idle",
        True,
        NOW - 30,
        NOW,
        title="Refactor billing",
        activity=Activity(
            model_id="claude-opus-5-5",
            git_branch="feat/billing",
            context_tokens=50_000,
            context_window=200_000,
            waiting_on="Approve schema change?",
            last_action="pytest tests/test_billing.py",
            last_response="\x1b[32mReady for next step.\x1b[0m\nLine two.",
            recap="Done refactoring",
        ),
    )
    waiting_session = Session(
        "codex",
        "Codex CLI",
        "other-raw-id",
        778,
        folder,
        Status.WAITING,
        "waiting",
        True,
        NOW - 10,
        NOW,
        waiting_for=WaitReason.PERMISSION,
        activity=Activity(waiting_on="Run git status?"),
    )
    current_sessions: list[Session] = [live_session, waiting_session]

    class StubAdapter:
        id = "claude"
        name = "Claude Code"

        def sessions(self, now: float) -> list[Session]:
            return list(current_sessions)

        def usage_limits(self, now: float) -> None:
            return None

    sent_calls: list[tuple[str, str, Session | None, object]] = []
    send_mode = "ok"

    def fake_send(
        target: str,
        message: str,
        *,
        expected: Session | None = None,
        tmux: object = None,
        **kwargs: object,
    ) -> send.SendResult:
        sent_calls.append((target, message, expected, tmux))
        if send_mode == "busy":
            return send.SendResult("failed", 1, "Claude Code is working")
        if send_mode == "uncertain":
            return send.SendResult(
                "failed",
                1,
                "typed the message into tmux pane %5 and pressed Enter, "
                "but Claude Code hasn't recorded it",
                expected,
                pane_id="%5",
            )
        return send.SendResult("sent", 0, "delivered", message_id="abc123", session=expected)

    readiness_issue: send.NotReady | None = None
    monkeypatch.setattr(send, "readiness", lambda s, *a, **kw: (None, readiness_issue))
    fake_tmux = Tmux(tty=None, run=lambda args: "", ttys=lambda pids: {})
    delivery_runners: list[Tmux] = []

    def make_delivery_tmux() -> Tmux:
        runner = Tmux(tty=None, run=lambda args: "", ttys=lambda pids: {})
        delivery_runners.append(runner)
        return runner

    state = data.RemoteState(
        demo=False,
        agents=[StubAdapter()],  # type: ignore[list-item]
        tmux=fake_tmux,
        tmux_factory=make_delivery_tmux,
        send_fn=fake_send,
    )
    store = tmp_path / "remote-devices.json"
    _, secret = devices.create_device("Pixel", path=store, now=time.time())
    name = "mac.home.ts.net:8443"
    cookie_pair = f"__Host-caseback_remote={secret}"

    # Default read-only server blocks POST /api/send even for a paired device.
    with server.Server(
        0, state.read, tailscale=name, demo=False, control=False, device_store=store
    ) as ro_app:
        worker = threading.Thread(target=ro_app.serve_forever, args=(0.01,), daemon=True)
        worker.start()
        try:
            st, _, body = _post_json(
                ro_app,
                "/api/send",
                json.dumps(
                    {
                        "session_id": state.alias(live_session.key),
                        "instance": state.instance_id(live_session),
                        "message": "hi",
                    }
                ).encode(),
                host=name,
                origin=ro_app.origin,
                cookie=cookie_pair,
            )
            assert st == 403
            assert json.loads(body)["error"] == "control_disabled"
        finally:
            ro_app.shutdown()
            worker.join(2)

    # Interactive server (`control=True`):
    with server.Server(
        0,
        state.read,
        tailscale=name,
        demo=False,
        control=True,
        load_control=lambda: state.read(control=True),
        send_message=state.send_message,
        device_store=store,
    ) as app:
        worker = threading.Thread(target=app.serve_forever, args=(0.01,), daemon=True)
        worker.start()
        try:
            # 1) Ephemeral bearer token stays strictly read-only and cannot POST /api/send.
            bearer = "Bearer " + app.token
            code, raw_ro = request(app, Host=name, Origin=app.origin, Authorization=bearer)
            assert code == 200
            snap_ro = json.loads(raw_ro)
            assert "control" not in snap_ro
            assert "last_response" not in snap_ro["sessions"][0]
            assert b"Ready for next step" not in raw_ro

            st, _, body = _post_json(
                app,
                "/api/send",
                json.dumps(
                    {
                        "session_id": state.alias(live_session.key),
                        "instance": state.instance_id(live_session),
                        "message": "hi",
                    }
                ).encode(),
                host=name,
                origin=app.origin,
                auth=bearer,
            )
            assert st == 401
            assert json.loads(body)["error"] == "paired_device_required"

            # 2) Paired device cookie sees rich context (without raw session IDs or ANSI escapes).
            code, raw_ctl = request(app, Host=name, Origin=app.origin, Cookie=cookie_pair)
            assert code == 200
            assert b"secret-raw-id" not in raw_ctl
            assert b"other-ra" not in raw_ctl
            assert b"\x1b" not in raw_ctl
            snap_ctl = json.loads(raw_ctl)
            assert snap_ctl["control"] is True
            claude_row = next(s for s in snap_ctl["sessions"] if s["agent"] == "claude")
            codex_row = next(s for s in snap_ctl["sessions"] if s["agent"] == "codex")
            assert claude_row["title"] == "Refactor billing"
            assert codex_row["title"] == ""
            assert claude_row["model"] == "claude-opus-5-5"
            assert claude_row["branch"] == "feat/billing"
            assert claude_row["last_response"] == "Ready for next step.\nLine two."
            assert claude_row["waiting_on"] == "Approve schema change?"
            assert claude_row["can_send"] is True

            # 3) CSRF / validation guards on POST /api/send.
            alias_id = claude_row["id"]
            inst_id = claude_row["instance"]
            payload = json.dumps(
                {"session_id": alias_id, "instance": inst_id, "message": "Proceed please"}
            ).encode()
            assert (
                _post_json(app, "/api/send", payload, host=name, origin=None, cookie=cookie_pair)[0]
                == 403
            )
            assert (
                _post_json(
                    app,
                    "/api/send",
                    payload,
                    host=name,
                    origin=app.origin,
                    fetch_site="same-site",
                    cookie=cookie_pair,
                )[0]
                == 403
            )
            assert (
                _post_json(
                    app,
                    "/api/send",
                    b'{"session_id":"not-hex","instance":"not-hex","message":"hi"}',
                    host=name,
                    origin=app.origin,
                    cookie=cookie_pair,
                )[0]
                == 400
            )
            assert (
                _post_json(
                    app,
                    "/api/send",
                    b"x" * 20_000,
                    host=name,
                    origin=app.origin,
                    cookie=cookie_pair,
                )[0]
                == 413
            )

            # 4) Valid POST /api/send delivers using an independent Tmux runner (no shared race).
            st, _, ok_body = _post_json(
                app, "/api/send", payload, host=name, origin=app.origin, cookie=cookie_pair
            )
            assert st == 200
            assert json.loads(ok_body) == {"ok": True, "status": "sent", "message_id": "abc123"}
            assert len(sent_calls) == 1
            assert sent_calls[0][:3] == (live_session.key, "Proceed please", live_session)
            assert sent_calls[0][3] is delivery_runners[0]
            assert sent_calls[0][3] is not fake_tmux

            # 5) Delivery failure surfaces as 409; unconfirmed paste returns delivery_uncertain.
            send_mode = "busy"
            st, _, fail_body = _post_json(
                app, "/api/send", payload, host=name, origin=app.origin, cookie=cookie_pair
            )
            assert st == 409
            assert json.loads(fail_body) == {
                "ok": False,
                "error": "not_sent",
                "reason": "Claude Code is working",
            }
            send_mode = "uncertain"
            st, _, unc_body = _post_json(
                app, "/api/send", payload, host=name, origin=app.origin, cookie=cookie_pair
            )
            assert st == 409
            assert json.loads(unc_body)["error"] == "delivery_uncertain"

            # 6) Unsent terminal prompt text is redacted from readiness reasons.
            readiness_issue = send.NotReady(
                "its prompt box doesn't look empty ('secret-terminal-draft' is left of the cursor)",
                True,
            )
            app.invalidate_cache()
            _, raw_redacted = request(app, Host=name, Origin=app.origin, Cookie=cookie_pair)
            assert b"secret-terminal-draft" not in raw_redacted
            red_row = next(
                s for s in json.loads(raw_redacted)["sessions"] if s["agent"] == "claude"
            )
            assert red_row["send_reason"] == "Prompt box is not empty in the terminal."
            readiness_issue = None

            # 7) Process replacement under same session key rejects stale instance ID.
            send_mode = "ok"
            replaced = Session(
                "claude",
                "Claude Code",
                "secret-raw-id",
                999,  # new PID
                folder,
                Status.IDLE,
                "idle",
                True,
                NOW + 100,  # new start time
                NOW + 100,
            )
            current_sessions[:] = [replaced, waiting_session]
            app.invalidate_cache()
            st, _, stale_body = _post_json(
                app, "/api/send", payload, host=name, origin=app.origin, cookie=cookie_pair
            )
            assert st == 409
            assert "restarted or ended" in json.loads(stale_body)["reason"]

            # 8) Disabling [send] at runtime immediately downgrades snapshots back to read-only.
            send_enabled_flag = False
            app.invalidate_cache()
            code, raw_downgraded = request(app, Host=name, Origin=app.origin, Cookie=cookie_pair)
            assert code == 200
            snap_down = json.loads(raw_downgraded)
            assert "control" not in snap_down
            assert "last_response" not in snap_down["sessions"][0]
            assert "waiting_on" not in snap_down["sessions"][0]
        finally:
            app.shutdown()
            worker.join(2)


def test_control_turn_context_and_safe_markdown_invariants(tmp_path: Path) -> None:
    from collections import deque

    from caseback.model import Event

    cwd = str(tmp_path / "repo")
    act = Activity(
        last_prompt="Please refactor `billing.py`",
        last_response="## Done\n- Updated `billing.py`",
        files={
            f"{cwd}/src/billing.py": NOW - 5,
            f"{cwd}/../../outside.py": NOW - 8,
            "/Users/secret/private/other.py": NOW - 10,
        },
        recent=deque(
            [
                Event(NOW - 20, "tool", "Edit src/billing.py"),
                Event(NOW - 5, "error", "Bash: pytest failed"),
            ]
        ),
        failures=deque(
            [
                (NOW - 30, "Bash: pytest"),
                (NOW - 20, "Bash: pytest"),
                (NOW - 10, "Bash: pytest"),
            ]
        ),
    )
    sess = Session(
        "claude",
        "Claude Code",
        "raw-123",
        501,
        cwd,
        Status.IDLE,
        "idle",
        True,
        NOW - 60,
        NOW,
        title="Refactor billing",
        activity=act,
    )
    snap = Snapshot(NOW, [sess], [], problems={})

    ro_bytes = data.snapshot(snap, salt=b"k" * 32, demo=False, links={}, control=False)
    assert b"Please refactor" not in ro_bytes
    assert b"billing.py" not in ro_bytes
    assert b"/Users/secret" not in ro_bytes
    ro_row = json.loads(ro_bytes)["sessions"][0]
    for field in ("title", "last_prompt", "recent", "files", "loop"):
        assert field not in ro_row

    ctl_bytes = data.snapshot(snap, salt=b"k" * 32, demo=False, links={}, control=True)
    assert b"/Users/secret" not in ctl_bytes
    ctl_row = json.loads(ctl_bytes)["sessions"][0]
    assert ctl_row["last_prompt"] == "Please refactor `billing.py`"
    assert ctl_row["files"] == ["src/billing.py", "outside.py", "other.py"]
    assert [e["text"] for e in ctl_row["recent"]] == [
        "Bash: pytest failed",
        "Edit src/billing.py",
    ]
    assert ctl_row["loop"] == {"call": "Bash: pytest", "count": 3}

    app_js = files("caseback.remote").joinpath("app.js").read_text(encoding="utf-8")
    assert "innerHTML" not in app_js
    assert "insertAdjacentHTML" not in app_js
    assert "renderMarkdown" in app_js

    # Verify renderMarkdown terminates cleanly on edge cases (nested fences, spaces in info
    # strings, inline triple backticks, empty headings, and long emphasis strings).
    import shutil
    import subprocess

    if shutil.which("node"):
        harness = (
            "const fs=require('fs'),vm=require('vm');\n"
            "const src=fs.readFileSync(process.argv[1],'utf8');\n"
            "const start=src.indexOf('function renderInline(');\n"
            "const end=src.indexOf('async function copyText(');\n"
            "const mk=(tag)=>({tag,className:'',children:[],"
            "append(...c){this.children.push(...c)}});\n"
            "const ctx={document:{createDocumentFragment:()=>mk('frag'),createElement:mk,"
            "createTextNode:(t)=>t},node:(tag,cls,...c)=>{const e=mk(tag);e.className=cls;"
            "e.append(...c);return e},div:(cls,...c)=>ctx.node('div',cls,...c)};\n"
            "vm.runInNewContext(src.slice(start,end),ctx);\n"
            "const cases=['````md\\n```py\\nx=1\\n```\\n````','```python title=a.py\\nx=1\\n```',"
            "'```foo``` bar','hello\\n# \\nworld','## \\nnext',"
            "'*'.repeat(4000),'`'.repeat(4000)];\n"
            "for(const c of cases){const res=ctx.renderMarkdown(c);"
            "if(!res.children.length)throw new Error('empty');}\n"
        )
        res = subprocess.run(
            ["node", "-e", harness, str(Path(__file__).parents[1] / "src/caseback/remote/app.js")],
            timeout=5,
            check=False,
            capture_output=True,
            text=True,
        )
        assert res.returncode == 0, res.stderr


def test_control_team_approval_endpoint_and_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from caseback import config, tasks, teams

    repo_dir = tmp_path / "myproj"
    repo_dir.mkdir()
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setattr(tasks, "board_path", lambda cwd: tmp_path / "board.db")
    monkeypatch.setattr(tasks, "read", lambda path: {})

    tid = "a" * 32
    now_t = time.time()
    teams.create_team(
        team_id=tid,
        project_cwd=str(repo_dir),
        strategy="balanced",
        lead=teams.LeadRecord(
            server="default",
            pane="%1",
            tty="/dev/ttys001",
            root_pid=100,
            started_at=now_t - 60,
            session_key="antigravity:lead-1",
            agent="antigravity",
        ),
        now=now_t - 60,
    )
    req_approve = teams.create_approval(
        team_id=tid,
        member_id="coder-1",
        role="code",
        agent="codex",
        agent_name="Codex CLI",
        model="gpt-6.3-astra",
        effort="high",
        read_only=False,
        cwd=str(repo_dir),
        worktree_path=str(tmp_path / "wt1"),
        branch="caseback/coder-1",
        prompt="Fix **billing** rounding bug",
        reason="Write delegation requires approval",
        now=now_t,
    )
    req_deny = teams.create_approval(
        team_id=tid,
        member_id="coder-2",
        role="code",
        agent="claude",
        agent_name="Claude Code",
        model="claude-opus-5-5",
        effort="medium",
        read_only=False,
        cwd=str(repo_dir),
        worktree_path=str(tmp_path / "wt2"),
        branch="caseback/coder-2",
        prompt="Rewrite config parser",
        reason="Write delegation requires approval",
        now=now_t + 1,
    )

    teams_enabled = True
    monkeypatch.setattr(
        config,
        "load_config",
        lambda: config.RoutingConfig(
            send_enabled=True, teams=config.TeamsConfig(enabled=teams_enabled)
        ),
    )

    class StubAdapter:
        id = "antigravity"
        name = "Antigravity CLI"

        def sessions(self, now: float) -> list[Session]:
            return [
                Session(
                    "antigravity",
                    "Antigravity CLI",
                    "lead-1",
                    100,
                    str(repo_dir),
                    Status.IDLE,
                    "idle",
                    True,
                    now_t - 60,
                    now_t,
                )
            ]

        def usage_limits(self, now: float) -> None:
            return None

    fake_tmux = Tmux(tty=None, run=lambda args: "", ttys=lambda pids: {})
    fake_tmux.teams = {"antigravity:lead-1": tid}
    dashboard_attached = True
    monkeypatch.setattr(fake_tmux, "refresh", lambda sessions: None)
    monkeypatch.setattr(fake_tmux, "has_attached_dashboard", lambda: dashboard_attached)
    state = data.RemoteState(
        demo=False,
        agents=[StubAdapter()],  # type: ignore[list-item]
        tmux=fake_tmux,
    )
    store = tmp_path / "remote-devices.json"
    dev, secret = devices.create_device("Pixel", path=store, now=time.time())
    name = "mac.example.ts.net"
    cookie_pair = f"__Host-caseback_remote={secret}"

    with server.Server(
        0,
        state.read,
        tailscale=name,
        demo=False,
        control=True,
        load_control=lambda: state.read(control=True),
        send_message=state.send_message,
        decide_approval=state.decide_approval,
        device_store=store,
    ) as app:
        worker = threading.Thread(target=app.serve_forever, args=(0.01,), daemon=True)
        worker.start()
        try:
            # Read-only bearer token hides approval IDs, fingerprints, and prompts.
            bearer = "Bearer " + app.token
            code, raw_ro = request(app, Host=name, Origin=app.origin, Authorization=bearer)
            assert code == 200
            assert b"Fix **billing**" not in raw_ro
            ro_reqs = json.loads(raw_ro)["teams"][0]["requests"]
            assert len(ro_reqs) == 2
            assert set(ro_reqs[0]) == {"provider", "role", "read_only"}

            # Paired device sees full approval review details without raw team/request IDs.
            code, raw_ctl = request(app, Host=name, Origin=app.origin, Cookie=cookie_pair)
            assert code == 200
            assert req_approve.request_id.encode() not in raw_ctl
            assert tid.encode() not in raw_ctl
            ctl_reqs = json.loads(raw_ctl)["teams"][0]["requests"]
            r1, r2 = ctl_reqs[0], ctl_reqs[1]
            assert r1["prompt"] == "Fix **billing** rounding bug"
            assert r1["branch"] == "caseback/coder-1"
            assert r1["fingerprint"] == req_approve.fingerprint

            approve_payload = json.dumps(
                {
                    "approval_id": r1["id"],
                    "fingerprint": r1["fingerprint"],
                    "decision": "approved",
                }
            ).encode()

            # Ephemeral token, missing origin, wrong fetch site, bad fingerprint are rejected.
            assert (
                _post_json(
                    app, "/api/approval", approve_payload, host=name, origin=app.origin, auth=bearer
                )[0]
                == 401
            )
            assert (
                _post_json(
                    app,
                    "/api/approval",
                    approve_payload,
                    host=name,
                    origin=None,
                    cookie=cookie_pair,
                )[0]
                == 403
            )
            assert (
                _post_json(
                    app,
                    "/api/approval",
                    approve_payload,
                    host=name,
                    origin=app.origin,
                    fetch_site="same-site",
                    cookie=cookie_pair,
                )[0]
                == 403
            )
            bad_fp = json.dumps(
                {
                    "approval_id": r1["id"],
                    "fingerprint": "0" * 64,
                    "decision": "approved",
                }
            ).encode()
            st, _, fp_body = _post_json(
                app, "/api/approval", bad_fp, host=name, origin=app.origin, cookie=cookie_pair
            )
            assert st == 409
            assert json.loads(fp_body)["error"] == "approval_changed"

            # Valid paired approval requires an attached terminal dashboard; deny still works.
            dashboard_attached = False
            st, _, dash_body = _post_json(
                app,
                "/api/approval",
                approve_payload,
                host=name,
                origin=app.origin,
                cookie=cookie_pair,
            )
            assert st == 409
            assert json.loads(dash_body)["error"] == "dashboard_required"
            dashboard_attached = True

            # Valid paired approval records decision with remote device audit trail.
            st, _, ok_body = _post_json(
                app,
                "/api/approval",
                approve_payload,
                host=name,
                origin=app.origin,
                cookie=cookie_pair,
            )
            assert st == 200
            assert json.loads(ok_body) == {"ok": True, "decision": "approved"}
            stored = teams.load_approval(tid, req_approve.request_id)
            assert stored is not None
            assert stored.status == "approved"
            assert stored.decided_by == f"remote:{dev.id}"

            # Replay is rejected as no longer pending.
            st, _, replay_body = _post_json(
                app,
                "/api/approval",
                approve_payload,
                host=name,
                origin=app.origin,
                cookie=cookie_pair,
            )
            assert st == 409
            assert json.loads(replay_body)["error"] == "not_found"

            # Disabling [teams] blocks remaining approval decisions.
            deny_payload = json.dumps(
                {
                    "approval_id": r2["id"],
                    "fingerprint": r2["fingerprint"],
                    "decision": "denied",
                }
            ).encode()
            teams_enabled = False
            assert (
                _post_json(
                    app,
                    "/api/approval",
                    deny_payload,
                    host=name,
                    origin=app.origin,
                    cookie=cookie_pair,
                )[0]
                == 403
            )
            teams_enabled = True

            # Valid paired denial works even without an attached dashboard.
            dashboard_attached = False
            st, _, deny_body = _post_json(
                app, "/api/approval", deny_payload, host=name, origin=app.origin, cookie=cookie_pair
            )
            assert st == 200
            assert json.loads(deny_body) == {"ok": True, "decision": "denied"}
            stored2 = teams.load_approval(tid, req_deny.request_id)
            assert stored2 is not None
            assert stored2.status == "denied"

            # Truncated approval prompt cannot be approved remotely (can still be denied).
            dashboard_attached = True
            long_req = teams.create_approval(
                team_id=tid,
                member_id="coder-3",
                role="code",
                agent="claude",
                agent_name="Claude Code",
                model="claude-opus-5-5",
                effort="high",
                read_only=False,
                cwd=str(repo_dir),
                worktree_path=str(tmp_path / "wt3"),
                branch="caseback/coder-3",
                prompt="x" * 35_000,
                reason="Long prompt",
                now=now_t + 2,
            )
            app.invalidate_cache()
            _, raw_long = request(app, Host=name, Origin=app.origin, Cookie=cookie_pair)
            r3 = json.loads(raw_long)["teams"][0]["requests"][0]
            assert r3["prompt_truncated"] is True
            assert r3["worktree"]
            long_approve = json.dumps(
                {
                    "approval_id": r3["id"],
                    "fingerprint": r3["fingerprint"],
                    "decision": "approved",
                }
            ).encode()
            st, _, trunc_body = _post_json(
                app, "/api/approval", long_approve, host=name, origin=app.origin, cookie=cookie_pair
            )
            assert st == 409
            assert json.loads(trunc_body)["error"] == "prompt_truncated"
            assert teams.load_approval(tid, long_req.request_id).status == "pending"  # type: ignore[union-attr]
        finally:
            app.shutdown()
            worker.join(2)
