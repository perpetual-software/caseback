from __future__ import annotations

import os
from pathlib import Path

import pytest

from caseback.agents.base import AgentOptions
from caseback.agents.claude import ClaudeCode
from caseback.agents.claude.sessions import config_dir, encode_cwd
from caseback.agents.process import pid_alive
from caseback.model import Status, WaitReason, sort_sessions

from conftest import NOW, FakeClaude, prompt, tool_result, tool_use


def source(fake: FakeClaude, **kwargs: bool) -> ClaudeCode:
    return ClaudeCode(AgentOptions(**kwargs), root=fake.root, is_alive=fake.is_alive)


def by_pid(fake: FakeClaude, **kwargs: bool) -> dict[int, Status]:
    return {s.pid: s.status for s in source(fake, **kwargs).sessions(NOW)}


def test_reads_a_session_and_its_transcript(fake_claude: FakeClaude) -> None:
    fake_claude.session(101, "s-101", "/work/app", status="busy", name="app")
    fake_claude.transcript("/work/app", "s-101", [{"type": "ai-title", "aiTitle": "Ship it"}])

    [s] = source(fake_claude).sessions(NOW)

    assert (s.agent, s.pid, s.cwd, s.status, s.alive) == (
        "claude",
        101,
        "/work/app",
        Status.BUSY,
        True,
    )
    assert s.label == "Ship it"
    assert s.started_at == NOW - 3600
    assert s.status_since == NOW - 30
    assert s.activity is not None


def test_idle_with_an_unanswered_tool_call_means_waiting(fake_claude: FakeClaude) -> None:
    """Older versions report "idle" at a permission prompt."""
    fake_claude.session(1, "a", "/w", status="idle")
    fake_claude.transcript("/w", "a", [tool_use("t1", "Bash", {"command": "deploy"})])
    [s] = source(fake_claude).sessions(NOW)
    assert (s.status, s.waiting_for) == (Status.WAITING, WaitReason.PERMISSION)


ASK = {"questions": [{"question": "Tea or coffee?"}]}


@pytest.mark.parametrize(
    ("waiting_for", "pending", "reason", "shown"),
    [
        # what Claude Code writes, as seen in a live session
        ("permission prompt", ("Bash", {"command": "deploy"}), WaitReason.PERMISSION,
         "Bash: deploy"),
        ("input needed", ("AskUserQuestion", ASK), WaitReason.QUESTION, "Tea or coffee?"),
        # the question may not be in the transcript yet; the file still says why
        ("input needed", None, WaitReason.QUESTION, ""),
        # an unanswered call that isn't what the session waits on is not shown
        ("input needed", ("Bash", {"command": "sleep 600"}), WaitReason.QUESTION, ""),
        # plan approval is recognised from the call, whatever the file says
        ("dialog open", ("ExitPlanMode", {"plan": "Ship it"}), WaitReason.PLAN, "Ship it"),
        ("dialog open", None, WaitReason.INPUT, ""),
        ("", None, WaitReason.INPUT, ""),
    ],
)  # fmt: skip
def test_why_a_session_is_waiting(
    fake_claude: FakeClaude,
    waiting_for: str,
    pending: tuple[str, dict[str, object]] | None,
    reason: WaitReason,
    shown: str,
) -> None:
    fake_claude.session(1, "a", "/w", status="waiting", waitingFor=waiting_for)
    records = [prompt("go", at=NOW - 100)]
    if pending:
        records.append(tool_use("t1", *pending))
    fake_claude.transcript("/w", "a", records)
    [s] = source(fake_claude).sessions(NOW)
    assert (s.status, s.waiting_for) == (Status.WAITING, reason)
    assert s.activity is not None
    assert s.activity.waiting_on == shown


def test_waiting_without_a_transcript_still_says_why(fake_claude: FakeClaude) -> None:
    fake_claude.session(1, "a", "/w", status="waiting", waitingFor="permission prompt")
    [s] = source(fake_claude).sessions(NOW)
    assert (s.status, s.waiting_for, s.activity) == (Status.WAITING, WaitReason.PERMISSION, None)


def test_idle_with_background_agents_still_working_is_busy(fake_claude: FakeClaude) -> None:
    fake_claude.session(1, "a", "/w", status="idle")
    launched = "Async agent launched successfully.\nagentId: a1b2c3"
    fake_claude.transcript(
        "/w",
        "a",
        [
            tool_use("bg", "Agent", {"description": "survey"}, at=NOW - 50),
            tool_result("bg", content=launched, at=NOW - 49),
        ],
    )
    [s] = source(fake_claude).sessions(NOW)
    assert (s.status, s.raw_status, s.waiting_for) == (Status.BUSY, "idle", None)
    assert s.activity is not None
    assert s.activity.background_agents == 1


def test_status_mapping(fake_claude: FakeClaude) -> None:
    fake_claude.session(1, "", "/w", status=None)  # nothing typed yet
    fake_claude.session(2, "b", "/w", status="shell")  # a background command still running
    fake_claude.session(3, "c", "/w", status="idle", alive=False)
    fake_claude.session(4, "d", "/w", status="dreaming")  # a state we don't know
    assert by_pid(fake_claude) == {1: Status.NEW, 2: Status.WATCHING, 4: Status.OTHER}
    assert by_pid(fake_claude, include_exited=True)[3] is Status.EXITED


def test_unknown_states_keep_what_the_agent_reported(fake_claude: FakeClaude) -> None:
    fake_claude.session(2, "b", "/w", status="dreaming")
    [s] = source(fake_claude).sessions(NOW)
    assert s.raw_status == "dreaming"


def test_desktop_app_sessions_are_hidden_unless_asked_for(fake_claude: FakeClaude) -> None:
    fake_claude.session(1, "a", "/w", entrypoint="claude-desktop")
    assert by_pid(fake_claude) == {}
    assert by_pid(fake_claude, include_desktop=True) == {1: Status.IDLE}


def test_finds_the_transcript_after_a_change_of_directory(fake_claude: FakeClaude) -> None:
    fake_claude.session(1, "moved", "/now/here")
    fake_claude.transcript("/started/there", "moved", [prompt("hello")])
    [s] = source(fake_claude).sessions(NOW)
    assert s.activity is not None
    assert s.activity.last_prompt == "hello"


def test_credential_files_are_never_opened(fake_claude: FakeClaude) -> None:
    fake_claude.session(1, "a", "/w")
    key = fake_claude.root / "sessions" / "1.abcdef.key"
    key.write_text("secret")
    key.chmod(0)
    try:
        assert by_pid(fake_claude) == {1: Status.IDLE}
    finally:
        key.chmod(0o600)


def test_bad_session_files_are_skipped(fake_claude: FakeClaude) -> None:
    (fake_claude.root / "sessions" / "9.json").write_text("{not json")
    (fake_claude.root / "sessions" / "8.json").write_text("[]")
    (fake_claude.root / "sessions" / "7.json").write_text('{"pid": "seven"}')
    assert source(fake_claude).sessions(NOW) == []


def test_no_claude_folder_means_no_sessions(tmp_path: Path) -> None:
    agent = ClaudeCode(root=tmp_path / "nothing")
    assert not agent.available()
    assert agent.sessions(NOW) == []


def test_forgets_transcripts_of_finished_sessions(fake_claude: FakeClaude) -> None:
    fake_claude.session(1, "a", "/w")
    fake_claude.transcript("/w", "a", [prompt("hi")])
    src = source(fake_claude)
    src.sessions(NOW)
    assert len(src._reader._transcripts) == 1
    fake_claude.alive.clear()
    src.sessions(NOW)
    assert src._reader._transcripts == {}


def test_sessions_that_need_attention_come_first(fake_claude: FakeClaude) -> None:
    fake_claude.session(1, "a", "/w", status="idle")
    fake_claude.session(2, "b", "/w", status="busy")
    fake_claude.session(3, "c", "/w", status="idle")
    fake_claude.transcript("/w", "c", [tool_use("t", "Bash", {})])
    ordered = sort_sessions(source(fake_claude).sessions(NOW))
    assert [s.pid for s in ordered] == [3, 2, 1]


def test_config_dir_follows_claude_config_dir(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "/opt/claude")
    assert config_dir() == Path("/opt/claude")
    monkeypatch.delenv("CLAUDE_CONFIG_DIR")
    assert config_dir() == Path.home() / ".claude"


def test_project_folder_encoding() -> None:
    assert encode_cwd("/Users/ana/my.app") == "-Users-ana-my-app"


def test_pid_alive() -> None:
    assert pid_alive(os.getpid())
    assert not pid_alive(0)
    assert not pid_alive(2**22 + 12345)  # above the default pid range


def test_closing_a_terminal_session_and_not_an_apps(fake_claude: FakeClaude) -> None:
    fake_claude.session(101, "s-101", "/work/app", status="busy")
    fake_claude.session(102, "s-102", "/work/app", entrypoint="claude-desktop")
    ended: list[tuple[int, str, float]] = []

    def end(pid: int, *, program: str, started_at: float) -> str | None:
        ended.append((pid, program, started_at))
        return None

    agent = ClaudeCode(
        AgentOptions(include_desktop=True), root=fake_claude.root,
        is_alive=fake_claude.is_alive, end=end,
    )  # fmt: skip
    found = {s.pid: s for s in agent.sessions(NOW)}
    assert agent.close(found[101]) is None
    assert ended == [(101, "claude", NOW - 3600)]
    why = agent.close(found[102])
    assert why is not None
    assert "app" in why
    assert len(ended) == 1
