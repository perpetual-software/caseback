"""The browser dashboard sees only the small, read-only projection."""

from __future__ import annotations

import hashlib
import json
import re
import socket
import struct
import sys
import threading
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
from caseback.remote import data, qr, server
from caseback.ui.tmux import Tmux

from conftest import NOW, FakeClaude, prompt


@contextmanager
def dashboard(tailscale: str | None = None) -> Iterator[server.Server]:
    with server.Server(0, data.reader(demo=True), tailscale=tailscale) as app:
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
    assert request(running, "/app.js", **nav)[0] == 403
    assert request(running, "/api/snapshot", Authorization=token, **nav)[0] == 403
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
    assert html
    assert js
    assert css
    assert not re.search(r"<script[^>]*>[^<]+</script>", html, re.IGNORECASE)
    assert "<style" not in html.lower()
    for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", "eval(", "new Function"):
        assert sink not in js
