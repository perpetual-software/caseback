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
    assert data["watching"] == ["Claude Code (demo)", "Antigravity CLI (demo)"]
    sessions = data["sessions"]
    assert [s["status"] for s in sessions] == ["waiting", "waiting", "busy", "busy", "idle", "new"]
    assert [s["waiting_for"] for s in sessions[:3]] == ["plan", "permission", None]
    assert sessions[0]["activity"]["waiting_on"].startswith("Fix the race")
    assert [s["activity"]["background_agents"] for s in sessions[2:4]] == [2, 0]
    assert sessions[5]["activity"] is None
    assert len(data["usage_limits"]) == 2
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
