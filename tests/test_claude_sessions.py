from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from caseback.agents.base import AgentOptions
from caseback.agents.claude import ClaudeCode
from caseback.agents.claude.agent import installed_version, newer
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


def test_a_background_agent_whose_meta_says_it_finished_is_not_running(
    fake_claude: FakeClaude,
) -> None:
    """Its report back can reach the transcript without naming its call; the meta file
    Claude Code keeps for it still says it has finished."""
    fake_claude.session(1, "a", "/w", status="idle")
    launched = "Async agent launched successfully.\nagentId: a1b2c3"
    path = fake_claude.transcript(
        "/w", "a",
        [tool_use("bg", "Agent", {"description": "survey"}, at=NOW - 50),
         tool_result("bg", content=launched, at=NOW - 49)],
    )  # fmt: skip
    folder = path.with_suffix("") / "subagents"
    folder.mkdir(parents=True)
    meta = {"agentType": "general-purpose", "description": "Survey", "toolUseId": "bg"}
    (folder / "agent-a1b2c3.meta.json").write_text(json.dumps({**meta, "finished": False}))
    agent = source(fake_claude)
    [s] = agent.sessions(NOW)
    assert s.status is Status.BUSY
    assert s.activity is not None
    assert [x.description for x in s.activity.subagents] == ["Survey"]
    (folder / "agent-a1b2c3.meta.json").write_text(json.dumps({**meta, "finished": True}))
    [s] = agent.sessions(NOW + 1)
    assert s.status is Status.IDLE
    assert s.activity is not None
    assert (s.activity.agents_running, s.activity.background_agents) == (0, 0)
    assert s.activity.subagents == []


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


# ── a newer Claude Code installed ────────────────────────────────────────────
def test_a_session_on_an_older_version_says_which_is_installed(
    fake_claude: FakeClaude, tmp_path: Path
) -> None:
    versions = tmp_path / "share" / "claude" / "versions"
    versions.mkdir(parents=True)
    (versions / "2.1.10").write_text("")  # the native installer's layout
    fake_claude.session(1, "old", "/w")  # 2.1.0
    fake_claude.session(2, "new", "/w", version="2.1.10")
    fake_claude.session(3, "app", "/w", entrypoint="claude-desktop")  # the app updates itself
    fake_claude.session(4, "gone", "/w", alive=False)
    agent = ClaudeCode(
        AgentOptions(include_exited=True, include_desktop=True),
        root=fake_claude.root, is_alive=fake_claude.is_alive,
        program=lambda name: versions / "2.1.10",
    )  # fmt: skip
    found = {s.session_id: s.update for s in agent.sessions(NOW)}
    assert found == {"old": "2.1.10", "new": "", "app": "", "gone": ""}


@pytest.mark.parametrize(
    ("layout", "found"),
    [
        ({"versions/2.1.341": ""}, "2.1.341"),
        ({"versions/latest": ""}, ""),
        ({"pkg/cli.js": "", "pkg/package.json": '{"name": "@anthropic-ai/claude-code", '
          '"version": "2.1.7"}'}, "2.1.7"),
        ({"pkg/cli.js": "", "pkg/package.json": '{"name": "other", "version": "9.0.0"}'}, ""),
        ({"pkg/cli.js": "", "pkg/package.json": "not json"}, ""),
        ({"pkg/cli.js": ""}, ""),
    ],
)  # fmt: skip
def test_the_installed_version_is_read_from_how_claude_was_installed(
    tmp_path: Path, layout: dict[str, str], found: str
) -> None:
    for name, text in layout.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text)
    program = tmp_path / next(iter(layout))
    assert installed_version(program) == found
    assert installed_version(None) == ""


@pytest.mark.parametrize(
    ("installed", "running", "is_newer"),
    [("2.1.341", "2.1.340", True), ("2.1.10", "2.1.9", True), ("2.1.340", "2.1.340", False),
     ("2.1.339", "2.1.340", False), ("", "2.1.340", False), ("2.1.341", "", False),
     ("2.2.0-beta", "2.1.0", False)],
)  # fmt: skip
def test_versions_compare_by_number(installed: str, running: str, is_newer: bool) -> None:
    assert newer(installed, running) is is_newer


def test_a_file_whose_pid_another_process_has_now_isnt_a_running_session(
    fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    # left by a crash or a reboot: its pid now belongs to a process started much later
    month_ago = NOW - 30 * 86400
    fake_claude.session(
        41, "11111111-1111-1111-1111-111111111111", "/w", startedAt=int(month_ago * 1000)
    )
    monkeypatch.setattr("caseback.agents.claude.sessions.start_time", lambda pid: NOW - 60)
    assert source(fake_claude).sessions(NOW) == []
    # the process it started: a little before it said so, or long before, for a
    # conversation resumed or cleared in a process already running
    for begun in (month_ago - 1, month_ago - 86400):
        monkeypatch.setattr("caseback.agents.claude.sessions.start_time", lambda pid, b=begun: b)
        [s] = source(fake_claude).sessions(NOW)
        assert s.alive


def test_a_session_whose_process_dies_and_whose_pid_goes_on_is_seen_to_end(
    fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_claude.session(41, "11111111-1111-1111-1111-111111111111", "/w")
    begun = {"at": NOW - 3600}
    monkeypatch.setattr("caseback.agents.claude.sessions.start_time", lambda pid: begun["at"])
    claude = source(fake_claude)
    assert [s.alive for s in claude.sessions(NOW)] == [True]
    begun["at"] = NOW + 10  # it crashed, and a new process has its pid
    assert claude.sessions(NOW + 20) != []  # trusted for a while
    assert claude.sessions(NOW + 120) == []


def test_a_clock_stepped_forward_doesnt_hide_a_session_for_good(
    fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = NOW - 600
    fake_claude.session(
        41, "11111111-1111-1111-1111-111111111111", "/w", startedAt=int(started * 1000)
    )
    begun = {"at": started + 10}  # the clock was 10s slow when it started, then set right
    monkeypatch.setattr("caseback.agents.claude.sessions.start_time", lambda pid: begun["at"])
    claude = source(fake_claude)
    assert [s.alive for s in claude.sessions(NOW)] == [True]  # not taken for a reused pid
    begun["at"] = started + 3600  # a step that large looks like one...
    claude = source(fake_claude)
    assert claude.sessions(NOW) == []
    begun["at"] = started  # ...but the answer is asked again
    assert claude.sessions(NOW + 30) == []
    assert [s.alive for s in claude.sessions(NOW + 90)] == [True]


def test_a_session_in_plan_mode_is_read_only(fake_claude: FakeClaude) -> None:
    sid = "22222222-2222-2222-2222-222222222222"
    fake_claude.session(42, sid, "/w")
    fake_claude.transcript("/w", sid, [prompt("look around", permissionMode="plan")])
    [s] = source(fake_claude).sessions(NOW)
    assert s.read_only
    fake_claude.transcript("/w", sid, [prompt("now fix it", permissionMode="default")])
    [s] = source(fake_claude).sessions(NOW)
    assert not s.read_only


def test_a_plan_waiting_for_approval_is_read_from_the_plan_it_wrote(
    fake_claude: FakeClaude,
) -> None:
    # Claude Code 2.1.341 records the ExitPlanMode call only once it's answered: until then
    # there's its plan file, and a "permission prompt"
    sid = "33333333-3333-3333-3333-333333333333"
    plan_file = fake_claude.root / "plans" / "tidy-the-parser.md"
    plan_file.parent.mkdir(parents=True)
    plan = "# Tidy the parser\n\n1. Split the tokenizer out\n2. Add tests"
    plan_file.write_text(plan)
    fake_claude.session(42, sid, "/w", status="waiting", waitingFor="permission prompt")
    records = [
        {"type": "permission-mode", "permissionMode": "plan"},
        prompt("tidy the parser"),
        tool_use("t1", "Write", {"file_path": str(plan_file), "content": "# draft"}),
        tool_result("t1"),
    ]
    fake_claude.transcript("/w", sid, records)
    [s] = source(fake_claude).sessions(NOW)
    assert (s.status, s.waiting_for) == (Status.WAITING, WaitReason.PLAN)
    assert s.activity is not None
    assert s.activity.waiting_on == "Tidy the parser"
    assert s.activity.last_response == plan  # the file as it is now, edits and all


def test_a_permission_prompt_after_a_new_prompt_isnt_the_old_plan(
    fake_claude: FakeClaude,
) -> None:
    sid = "44444444-4444-4444-4444-444444444444"
    plan_file = fake_claude.root / "plans" / "old.md"
    plan_file.parent.mkdir(parents=True)
    plan_file.write_text("# Old plan")
    fake_claude.session(42, sid, "/w", status="waiting", waitingFor="permission prompt")
    records = [
        {"type": "permission-mode", "permissionMode": "plan"},
        tool_use("t1", "Write", {"file_path": str(plan_file), "content": "# Old plan"}),
        tool_result("t1"),
        prompt("now look at the logs", NOW - 20),
    ]
    fake_claude.transcript("/w", sid, records)
    [s] = source(fake_claude).sessions(NOW)
    assert s.waiting_for is WaitReason.PERMISSION


@pytest.mark.parametrize("sidechain", [False, True])
def test_a_plans_file_written_outside_plan_mode_or_by_a_sub_agent_isnt_its_plan(
    fake_claude: FakeClaude, sidechain: bool
) -> None:
    sid = "55555555-5555-5555-5555-555555555555"
    fake_claude.session(42, sid, "/w", status="waiting", waitingFor="permission prompt")
    write = tool_use("t1", "Write", {"file_path": "/w/docs/plans/q3.md", "content": "# Q3"})
    records = [prompt("update the Q3 plan"), write, tool_result("t1")]
    if sidechain:  # in plan mode, but a sub-agent's
        write["isSidechain"] = True
        records.insert(0, {"type": "permission-mode", "permissionMode": "plan"})
    else:  # then you switch to plan mode
        records.append({"type": "permission-mode", "permissionMode": "plan"})
    fake_claude.transcript("/w", sid, records)
    [s] = source(fake_claude).sessions(NOW)
    assert s.waiting_for is WaitReason.PERMISSION
