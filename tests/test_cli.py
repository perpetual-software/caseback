from __future__ import annotations

import io
import json
from pathlib import Path

import pytest

from caseback import __version__
from caseback.cli import main

from conftest import FakeClaude, prompt


def test_version(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exit_info:
        main(["--version"])
    assert exit_info.value.code == 0
    assert capsys.readouterr().out.strip() == f"caseback {__version__}"


def test_demo_json_has_a_stable_shape(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--demo", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["schema_version"] == 1
    assert data["watching"] == ["Claude Code (demo)", "Codex CLI (demo)", "Antigravity CLI (demo)"]
    sessions = data["sessions"]
    assert [s["status"] for s in sessions] == ["waiting", "waiting", "busy", "busy", "idle", "new"]
    assert [s["waiting_for"] for s in sessions[:3]] == ["plan", "permission", None]
    assert sessions[0]["activity"]["waiting_on"].startswith("Fix the race")
    assert [s["activity"]["background_agents"] for s in sessions[2:4]] == [2, 0]
    assert sessions[5]["activity"] is None
    assert [s["agent"] for s in sessions[:2]] == ["demo", "demo-codex"]
    assert [lim["plan"] for lim in data["usage_limits"]] == ["Team", "Plus", "AI Pro"]
    assert [w["label"] for w in data["usage_limits"][0]["windows"]] == ["5h", "week"]
    assert data["problems"] == {}


def test_once_prints_plain_text_to_a_pipe(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("FORCE_COLOR", raising=False)
    assert main(["--demo", "--once"]) == 0
    out = capsys.readouterr().out
    assert "caseback" in out
    assert "Add rate limiting to the public API" in out
    assert "\x1b[" not in out


def test_force_color(capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("FORCE_COLOR", "1")
    assert main(["--demo", "--once"]) == 0
    assert "\x1b[" in capsys.readouterr().out


def test_real_sessions_as_json(
    fake_claude: FakeClaude,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    isolated_cache: Path,
) -> None:
    import os

    fake_claude.session(os.getpid(), "s-1", "/work/app", status="busy")
    fake_claude.transcript("/work/app", "s-1", [prompt("ship it")])
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(fake_claude.root))
    assert main(["--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    [s] = data["sessions"]
    assert (s["status"], s["activity"]["last_prompt"]) == ("busy", "ship it")
    assert data["usage_limits"] == []
    assert data["watching"] == ["Claude Code"]


def test_statusline_command(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], isolated_cache: Path
) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO('{"model": {"display_name": "Opus"}}'))
    assert main(["claude", "statusline"]) == 0
    assert capsys.readouterr().out == "Opus\n"


def test_live_view_needs_a_terminal(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--demo"]) == 2
    assert "needs a terminal" in capsys.readouterr().err


def test_once_and_json_are_exclusive() -> None:
    with pytest.raises(SystemExit):
        main(["--once", "--json"])


def test_agents_lists_the_built_in_adapters(
    capsys: pytest.CaptureFixture[str], fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(fake_claude.root))
    assert main(["agents"]) == 0
    out = capsys.readouterr().out
    rows = {line.split()[0]: line.split() for line in out.splitlines()[1:]}
    assert rows["claude"][1:4] == ["Claude", "Code", "yes"]
    assert rows["antigravity"][1:4] == ["Antigravity", "CLI", "no"]  # none on this test machine
    assert rows["codex"][1:4] == ["Codex", "CLI", "no"]
    assert "statusline" in out


def test_unknown_agent_command(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["claude", "nope"]) == 2
    assert "commands: statusline" in capsys.readouterr().err


def test_asking_for_an_unknown_agent_is_reported_not_fatal(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["--agent", "nonesuch", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["watching"] == []
    assert "no such agent" in data["problems"]["nonesuch"]


def test_negative_window_is_rejected() -> None:
    with pytest.raises(SystemExit):
        main(["--window", "-100", "--once"])


def test_compact_and_no_animation_flags(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--demo", "--once", "--compact", "--no-animation"]) == 0
    out = capsys.readouterr().out
    assert "● BUSY" in out  # static glyph, not spinner
    assert "caseback" in out


def test_no_usage_commands_flag() -> None:
    from caseback.cli import parse_args

    assert not parse_args([]).no_usage_commands
    assert parse_args(["--no-usage-commands"]).no_usage_commands


def test_agents_reports_unreadable_without_losing_name(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from caseback.agents import registry
    from caseback.agents.claude import ClaudeCode

    def boom(self: ClaudeCode) -> bool:
        raise PermissionError("denied")

    monkeypatch.setattr(ClaudeCode, "available", boom)
    spec = registry.AgentSpec("claude", "caseback.agents.claude:ClaudeCode", "built-in")
    monkeypatch.setattr(registry, "specs", lambda: {"claude": spec})
    assert main(["agents"]) == 0
    out = capsys.readouterr().out
    assert "Claude Code" in out
    assert "unreadable:" in out
    assert "statusline" in out


def test_agent_filter_scopes_shared_live_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sys

    from caseback import cli
    from caseback.agents.claude import ClaudeCode
    from caseback.ui import live

    seen: list[dict[str, object]] = []

    class StubLiveView:
        def __init__(self, *args: object, **kwargs: object) -> None:
            seen.append(dict(kwargs))

        def run(self) -> None:
            pass

    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(live, "LiveView", StubLiveView)
    monkeypatch.setattr(cli, "watched_agents", lambda args, home: ([ClaudeCode()], {}))
    assert main(["--here", "-a", "claude"]) == 0
    assert seen[0]["marks"] is not None
    assert seen[0]["running"] is not None
    assert seen[0]["reopen"] is not None
    assert seen[0]["only_agents"] == frozenset({"claude"})
    assert main(["--here"]) == 0
    assert seen[1]["only_agents"] is None


@pytest.fixture
def routing(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """`route` and `ask` with every agent installed and its program found, and a config
    folder of the test's: the same on a machine with no agents (CI) as on yours."""
    for adapter in ("claude.agent.ClaudeCode", "codex.agent.CodexCLI",
                    "antigravity.agent.AntigravityCLI"):  # fmt: skip
        monkeypatch.setattr(f"caseback.agents.{adapter}.available", lambda _self: True)
    monkeypatch.setattr("caseback.route.shutil.which", lambda b: f"/bin/{b}")
    monkeypatch.setattr("caseback.ask.shutil.which", lambda b: f"/bin/{b}")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.chdir(tmp_path)
    return tmp_path / "config" / "caseback" / "config.toml"


@pytest.mark.parametrize(
    ("argv", "said"),
    [
        (["route", "--role", "reveiw"], "unknown role 'reveiw' (roles: default, code, review"),
        (["route", "-a", "bogus"], "unknown agent 'bogus' (known: "),
        (["route", "--other-than", "claude,bogus"], "unknown agent 'bogus'"),
        (["route", "-a", "claude", "-a", "codex"], "give -a/--agent once"),
        (["route", "--cwd", "/no/such/folder"], "folder doesn't exist: /no/such/folder"),
        (["route", "--model", "a b"], "invalid model id: 'a b'"),
        (["ask", "--dry-run", "-a", "codex", "--model", "opus", "x"], "opus is a claude model"),
        (["wait", "-a", "bogus", "--timeout", "0"], "bogus: no such agent"),
    ],
)
def test_a_request_that_cant_be_right_is_refused_not_guessed(
    routing: Path, capsys: pytest.CaptureFixture[str], argv: list[str], said: str
) -> None:
    assert main([*argv, "--no-usage-commands"]) == 2
    assert said in capsys.readouterr().err


@pytest.mark.parametrize(
    "argv",
    [["ask", "--dry-run", "--keep", "x"], ["ask", "--dry-run", "--from", "garbage", "x"]],
)
def test_ask_options_that_do_nothing_here_are_refused(routing: Path, argv: list[str]) -> None:
    with pytest.raises(SystemExit) as exited:
        main(argv)
    assert exited.value.code == 2


def test_a_dry_run_shows_a_command_you_can_paste(
    routing: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["ask", "--dry-run", "-a", "claude", "--no-usage-commands", "fix", "$HOME"]) == 0
    assert out_line(capsys) == "command: claude --model=sonnet -- 'fix $HOME'"
    long = "x" * 500
    assert main(["ask", "--dry-run", "-a", "claude", "--no-usage-commands", long]) == 0
    assert out_line(capsys).endswith("-- '<500 characters>'")


def out_line(capsys: pytest.CaptureFixture[str]) -> str:
    return capsys.readouterr().out.splitlines()[1]


def test_a_read_only_role_can_be_started_writable(
    routing: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    argv = ["ask", "--dry-run", "-a", "codex", "--role", "review", "--no-usage-commands", "x"]
    assert main(argv) == 0
    assert "--sandbox=read-only" in out_line(capsys)
    assert main([*argv, "--no-read-only"]) == 0
    assert "--sandbox=read-only" not in out_line(capsys)


def test_config_mistakes_are_said(routing: Path, capsys: pytest.CaptureFixture[str]) -> None:
    routing.parent.mkdir(parents=True)
    routing.write_text("[role.code]\ncandidates = ['codex']\n")
    assert main(["route", "--no-usage-commands"]) == 0
    assert "unknown table or key 'role'" in capsys.readouterr().err


def test_route_json_is_versioned_and_says_where(
    routing: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["route", "--json", "--cwd", ".", "--no-usage-commands"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["schema_version"] == 1
    assert Path(data["cwd"]).is_absolute()


def test_an_agents_reply_cant_reach_the_terminal_as_an_escape() -> None:
    from caseback.cli import _safe

    assert _safe("ok\x1b]52;c;ZXZpbA==\x07\n\tdone") == "ok]52;c;ZXZpbA==\n\tdone"


def test_agents_has_help_and_takes_nothing_else(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["agents", "--help"]) == 0
    assert capsys.readouterr().out.startswith("usage: caseback agents")
    assert main(["agents", "claude"]) == 2


def test_what_route_and_ask_print_from_agents_files_cant_reach_the_terminal(
    routing: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from caseback.agents.claude.agent import ClaudeCode

    monkeypatch.setattr(ClaudeCode, "name", "Claude\x1b]0;owned\x07 Code")
    assert main(["route", "-a", "claude", "--no-usage-commands"]) == 0
    assert main(["ask", "--dry-run", "-a", "claude", "--no-usage-commands", "x\x9b31m"]) == 0
    out = capsys.readouterr().out
    assert "\x1b" not in out
    assert "\x07" not in out
    assert "\x9b" not in out


# ── caseback send ───────────────────────────────────────────────────────────
def _turn_send_on(config_file: Path) -> None:
    config_file.parent.mkdir(parents=True, exist_ok=True)
    config_file.write_text("[send]\nenabled = true\n")


def test_send_is_off_until_turned_on(routing: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["send", "--no-usage-commands", "invoices", "hello"]) == 2
    err = capsys.readouterr().err
    assert "caseback send is off" in err
    assert f"add this to {routing}" in err


@pytest.mark.parametrize("argv", [["send"], ["send", "--timeout", "5", "invoices", "hi"]])
def test_send_options_that_cant_be_right_are_refused(routing: Path, argv: list[str]) -> None:
    with pytest.raises(SystemExit) as exited:
        main([*argv, "--no-usage-commands"])
    assert exited.value.code == 2


def test_send_prints_the_reply_or_the_sessions_to_choose_from(
    routing: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from caseback import send
    from caseback.model import Session, Status

    _turn_send_on(routing)
    two = tuple(
        Session("claude", "Claude Code", sid, 1, "/w", Status.IDLE, "idle", True, 0, 0, title=t)
        for sid, t in (("a1", "Invoices"), ("b2", "Invoices \x1b[31mPR"))
    )
    asked: list[dict[str, object]] = []

    def fake_send(target: str, message: str, **kw: object) -> send.SendResult:
        asked.append({"target": target, "message": message, **kw})
        if target == "invoices":
            return send.SendResult("failed", 2, "'invoices' matches 2 sessions", matches=two)
        return send.SendResult("done", 0, "sent", two[0], response="Added \x1b[2Jit")

    monkeypatch.setattr(send, "send", fake_send)
    assert main(["send", "--no-usage-commands", "invoices", "add", "the", "fix"]) == 2
    err = capsys.readouterr().err
    assert "claude:a1  Claude Code  Invoices  /w" in err
    assert "\x1b" not in err
    assert main(["send", "--no-usage-commands", "--wait", "claude:a1", "add it"]) == 0
    assert capsys.readouterr().out == "Added [2Jit\n"
    assert asked[0]["message"] == "add the fix"
    assert asked[1]["timeout"] == send.DEFAULT_TIMEOUT
    assert asked[1]["wait"] is True
    assert isinstance(asked[1]["my_pid"], int)
    assert asked[1]["terminal"] is False  # stdin isn't a terminal under pytest
    monkeypatch.setenv("CODEX_THREAD_ID", "019a-th")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "not-used")  # no adapter names it
    assert main(["send", "--no-usage-commands", "claude:a1", "again"]) == 0
    assert asked[2]["env_keys"] == ["codex:019a-th"]


def test_send_list_says_why_a_session_cant_take_a_message(
    routing: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from caseback import cli
    from caseback.model import Session, Snapshot, Status

    s = Session("claude", "Claude Code", "a1", 4242, "/w", Status.IDLE, "idle", True, 0, 0)
    monkeypatch.setattr(cli, "gather", lambda agents, now, problems: Snapshot(now, [s]))
    monkeypatch.setattr("caseback.cli.shutil.which", lambda name: f"/bin/{name}")
    assert main(["send", "--list", "--json", "--no-usage-commands"]) == 0
    listing = json.loads(capsys.readouterr().out)
    assert listing["send_enabled"] is False
    rows = listing["sessions"]
    assert rows == [
        {
            "session_key": "claude:a1",
            "agent": "claude",
            "title": "a1",
            "cwd": "/w",
            "status": "idle",
            "pane_id": None,
            "ready": False,
            "reason": "no tmux server is running, so no session can be reached",
        }
    ]
    assert main(["send", "--list", "--no-usage-commands", "nothing"]) == 0
    out = capsys.readouterr().out
    assert "sending is off until" in out
    assert "no running sessions match 'nothing'" in out


@pytest.mark.parametrize("broken", [False, True])
def test_doctor_checks_readers_without_usage_commands(
    broken: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from caseback.agents import registry

    from plugin_agents import OtherAgent

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setattr("caseback.cli.shutil.which", lambda name: None)
    specs = {"other": registry.AgentSpec("other", "plugin_agents:OtherAgent", "test")}
    if broken:
        specs["crashing"] = registry.AgentSpec("crashing", "plugin_agents:CrashingAgent", "test")
    monkeypatch.setattr(registry, "specs", lambda: specs)
    seen: list[bool] = []

    def limits(agent: OtherAgent, now: float) -> None:
        seen.append(agent.options.usage_commands)

    monkeypatch.setattr(OtherAgent, "usage_limits", limits)
    assert main(["doctor"]) == int(broken)
    out = capsys.readouterr().out
    assert "Other Agent  1 session" in out
    assert "Port the parser" not in out
    assert "tmux  missing" in out
    assert ("format changed" in out) is broken
    assert seen
    assert not any(seen)


def test_doctor_reports_config_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setattr("caseback.cli.registry.specs", lambda: {})
    (tmp_path / "caseback").mkdir()
    (tmp_path / "caseback/config.toml").write_text('[send]\nenabled="yes"')
    assert main(["doctor"]) == 1
    out = capsys.readouterr().out
    assert "enabled should be true or false" in out
    assert "No agents detected" in out


def test_install_messaging_skill_is_explicit_and_never_overwrites(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "custom"))
    assert main(["send", "--install-skill"]) == 0
    assert main(["send", "--install-skill"]) == 0
    path = Path("skills/caseback-send/SKILL.md")
    first = tmp_path / ".agents" / path
    assert first.read_text() == (tmp_path / "custom" / path).read_text()
    first.write_text("my own skill")
    assert main(["send", "--install-skill"]) == 1
    assert first.read_text() == "my own skill"


def test_history_json_reads_only_local_previews(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["send", "--history", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["messages"] == []
