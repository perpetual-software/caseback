"""The adapter interface: registry, plugins, collection, and the contract."""

from __future__ import annotations

from dataclasses import replace
from importlib.metadata import EntryPoint
from pathlib import Path

import pytest

from caseback.agents import registry
from caseback.agents.base import AgentOptions
from caseback.agents.claude import ClaudeCode
from caseback.agents.contract import check_agent
from caseback.collect import gather
from caseback.demo import DemoAgent
from caseback.model import Activity, Session, Status, UsageLimits
from caseback.ui.text import Painter
from caseback.ui.view import Context, render

from conftest import NOW, FakeClaude, prompt
from plugin_agents import AbsentAgent, CrashingAgent, OtherAgent


def plugins(monkeypatch: pytest.MonkeyPatch, **targets: str) -> None:
    """Pretend packages declaring these `caseback.agents` entry points are installed."""
    eps = [EntryPoint(name, value, registry.ENTRY_POINT_GROUP) for name, value in targets.items()]
    monkeypatch.setattr(registry, "entry_points", lambda group: eps)


# ── registry ────────────────────────────────────────────────────────────────
def test_plugins_are_found_through_entry_points(monkeypatch: pytest.MonkeyPatch) -> None:
    plugins(monkeypatch, other="plugin_agents:OtherAgent")
    known = registry.specs()
    assert set(known) == {"antigravity", "claude", "codex", "other"}
    assert known["other"].load() is OtherAgent


def test_built_ins_win_over_a_plugin_with_the_same_id(monkeypatch: pytest.MonkeyPatch) -> None:
    plugins(monkeypatch, claude="plugin_agents:OtherAgent")
    assert registry.specs()["claude"].load() is ClaudeCode


def test_by_default_only_agents_found_on_this_machine_are_loaded(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "no-claude-here"))
    plugins(monkeypatch, other="plugin_agents:OtherAgent", absent="plugin_agents:AbsentAgent")
    loaded = registry.load()
    assert [a.id for a in loaded.agents] == ["other"]
    assert loaded.problems == {}


def test_asking_for_an_agent_loads_it_even_if_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    plugins(monkeypatch, absent="plugin_agents:AbsentAgent")
    assert [a.id for a in registry.load(["absent"]).agents] == ["absent"]


def test_options_reach_the_adapter(monkeypatch: pytest.MonkeyPatch) -> None:
    plugins(monkeypatch, other="plugin_agents:OtherAgent")
    [agent] = registry.load(["other"], AgentOptions(include_exited=True)).agents
    [session] = agent.sessions(NOW)
    assert session.status is Status.EXITED


@pytest.mark.parametrize(
    ("agent_id", "target", "reason"),
    [
        ("broken", "plugin_agents:BrokenAgent", "isn't installed"),
        ("imposter", "plugin_agents:NotAnAgent", "not a caseback Agent"),
        ("misnamed", "plugin_agents:OtherAgent", "has id 'other'"),
        ("missing", "no_such_module:Agent", "No module named"),
    ],
)
def test_a_bad_plugin_is_reported_not_fatal(
    monkeypatch: pytest.MonkeyPatch, agent_id: str, target: str, reason: str
) -> None:
    plugins(monkeypatch, **{agent_id: target}, other="plugin_agents:OtherAgent")
    loaded = registry.load([agent_id, "other"])
    assert [a.id for a in loaded.agents] == ["other"]
    assert reason in loaded.problems[agent_id]


def test_unknown_ids_are_problems() -> None:
    assert "no such agent" in registry.load(["nonesuch"]).problems["nonesuch"]


# ── collecting from several agents ──────────────────────────────────────────
def test_sessions_from_every_agent_are_merged_and_sorted(fake_claude: FakeClaude) -> None:
    fake_claude.session(1, "c-1", "/work/app", status="idle")
    fake_claude.transcript("/work/app", "c-1", [prompt("hi")])
    claude = ClaudeCode(root=fake_claude.root, is_alive=fake_claude.is_alive)

    snap = gather([claude, OtherAgent()], NOW)

    assert [(s.agent, s.status) for s in snap.sessions] == [
        ("other", Status.BUSY),
        ("claude", Status.IDLE),
    ]
    assert snap.watching == ["Claude Code", "Other Agent"]
    assert [lim.agent for lim in snap.limits] == ["other"]


def test_one_failing_agent_does_not_hide_the_others() -> None:
    snap = gather([CrashingAgent(), OtherAgent()], NOW)
    assert [s.agent for s in snap.sessions] == ["other"]
    assert snap.problems == {"Crashing Agent": "couldn't read sessions: format changed"}


def test_an_adapter_that_failed_to_load_counts_as_unread() -> None:
    # or its running sessions, absent, would be dropped from the list `u` reopens
    problems = {
        "plug": "failed to load: boom",
        "config.toml": "unknown key",
        "nope": "no such agent",
    }
    snap = gather([OtherAgent()], NOW, problems)
    assert snap.unread == ["plug"]


def test_mixed_agents_render_with_their_names() -> None:
    snap = gather([DemoAgent(home="/home/dev", started=NOW), OtherAgent()], NOW)
    ctx = Context(now=NOW, width=100, home="/home/dev", painter=Painter(color=False))
    text = render(snap, ctx)
    tops = [line for line in text.splitlines() if line.startswith("╭")]
    assert any(line.endswith(" Other Agent ─ 5s ─╮") for line in tops)
    assert sum(" Claude Code (demo) ─" in line for line in tops) == 6  # every card says whose
    assert "◷ Other Agent" in text


# ── the contract every adapter must meet ────────────────────────────────────
def test_claude_adapter_meets_the_contract(fake_claude: FakeClaude, isolated_cache: Path) -> None:
    fake_claude.session(1, "a", "/w", status="busy")
    fake_claude.session(2, "", "/w", status=None)
    fake_claude.transcript("/w", "a", [prompt("hi")])
    agent = ClaudeCode(root=fake_claude.root, is_alive=fake_claude.is_alive)
    assert check_agent(agent, NOW) == []
    assert check_agent(ClaudeCode(root=fake_claude.root / "missing"), NOW) == []


@pytest.mark.parametrize("agent", [DemoAgent(home="/h", started=NOW), OtherAgent(), AbsentAgent()])
def test_reference_adapters_meet_the_contract(agent: OtherAgent | DemoAgent) -> None:
    assert check_agent(agent, NOW) == []


def test_the_contract_catches_mistakes() -> None:
    class Sloppy(OtherAgent):
        id = "Not Valid"
        name = ""

        def sessions(self, now: float) -> list:  # type: ignore[type-arg]
            [good] = super().sessions(now)
            good.agent = "someone-else"
            return [good, good, "not a session"]

    problems = check_agent(Sloppy(), NOW)
    assert any("id 'Not Valid'" in p for p in problems)
    assert "name is empty" in problems
    assert any("agent/agent_name" in p for p in problems)
    assert any("duplicate key" in p for p in problems)
    assert any("not Session" in p for p in problems)
    assert check_agent(CrashingAgent(), NOW)[-1].startswith("sessions() raised")


def test_fields_an_agent_does_not_report_are_left_off_the_card() -> None:
    snap = gather([OtherAgent()], NOW)
    ctx = Context(now=NOW, width=90, home="/home/dev", painter=Painter(color=False))
    text = render(snap, ctx)
    assert "Port the parser" in text
    assert "ctx " not in text  # no context size reported
    assert "Σ " not in text  # no token counts reported
    assert "activity " not in text  # no tool calls reported


def test_both_kinds_of_failure_from_one_agent_are_kept() -> None:
    class AllBroken(CrashingAgent):
        def usage_limits(self, now: float) -> UsageLimits:
            raise RuntimeError("no limits file")

    problem = gather([AllBroken()], NOW).problems["Crashing Agent"]
    assert "format changed" in problem
    assert "no limits file" in problem


def test_contract_checks_optional_launch_and_env_methods() -> None:
    from caseback.model import Conversation

    class BadOptional(OtherAgent):
        env = ("",)

        def recent(self, limit: int) -> list[Conversation]:
            return [Conversation("wrong-agent", "1", "title", "/w", NOW)]

        def start_command(self, cwd: str) -> list[str] | None:
            return []

        def resume_command(self, conversation: Conversation) -> list[str] | None:
            return [""]

    problems = check_agent(BadOptional(), NOW)
    assert any("env" in p for p in problems)
    assert any("wrong-agent" in p or "agent must be" in p for p in problems)
    assert any("start_command()" in p for p in problems)
    assert any("resume_command()" in p for p in problems)


def test_gather_fills_git_branch_from_cwd_for_any_adapter(tmp_path: Path) -> None:
    from caseback.agents.io import git_branch

    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / ".git" / "HEAD").write_text("ref: refs/heads/feat/uniform\n")
    sub = repo / "nested" / "dir"
    sub.mkdir(parents=True)
    assert git_branch(str(sub)) == "feat/uniform"

    # Linked worktree (.git file pointing at gitdir)
    wt_gitdir = tmp_path / "gitdir"
    wt_gitdir.mkdir()
    (wt_gitdir / "HEAD").write_text("ref: refs/heads/wt-branch\n")
    wt = tmp_path / "worktree"
    wt.mkdir()
    (wt / ".git").write_text(f"gitdir: {wt_gitdir}\n")
    assert git_branch(str(wt)) == "wt-branch"

    class RepoAgent(OtherAgent):
        def sessions(self, now: float) -> list:  # type: ignore[type-arg]
            [s] = super().sessions(now)
            s.cwd = str(sub)
            assert s.activity is not None
            s.activity.git_branch = ""
            return [s]

    snap = gather([RepoAgent()], NOW)
    assert snap.sessions[0].activity is not None
    assert snap.sessions[0].activity.git_branch == "feat/uniform"


def test_a_branch_switch_shows_and_the_adapters_own_activity_is_untouched(
    tmp_path: Path,
) -> None:
    (tmp_path / ".git").mkdir()
    head = tmp_path / ".git" / "HEAD"
    head.write_text("ref: refs/heads/main\n")
    kept = Activity()  # adapters hand out the same activity on every refresh

    class Persistent(OtherAgent):
        def sessions(self, now: float) -> list:  # type: ignore[type-arg]
            [s] = super().sessions(now)
            s.cwd, s.activity = str(tmp_path), kept
            return [s]

    agent = Persistent()
    first = gather([agent], NOW).sessions[0].activity
    assert first is not None
    assert first.git_branch == "main"
    head.write_text("ref: refs/heads/fix\n")
    second = gather([agent], NOW).sessions[0].activity
    assert second is not None
    assert second.git_branch == "fix"
    assert kept.git_branch == ""


def test_restarting_resumes_the_conversation_or_starts_afresh_without_one() -> None:
    sid = "0f6c7a3e-1d2b-4c5d-8e9f-0a1b2c3d4e5f"
    s = Session(
        agent="claude", agent_name="Claude Code", session_id=sid, pid=1, cwd="/w",
        status=Status.IDLE, raw_status="idle", alive=True, started_at=NOW, status_since=NOW,
    )  # fmt: skip
    agent = ClaudeCode(ps=lambda args: "claude --model=opus\n")
    assert agent.restart_command(s) == ["claude", "--resume", sid]
    assert agent.restart_command(replace(s, status=Status.NEW)) == ["claude"]
    # no conversation yet: the mode it was started in, read from its command line
    planning = ClaudeCode(ps=lambda args: "claude --permission-mode=plan -- review --x\n")
    assert planning.restart_command(replace(s, status=Status.NEW)) == [
        "claude", "--permission-mode", "plan",
    ]  # fmt: skip
    prompt_only = ClaudeCode(ps=lambda args: "claude -- try --permission-mode plan\n")
    assert prompt_only.restart_command(replace(s, status=Status.NEW)) == ["claude"]
    in_mode = replace(s, activity=Activity(permission_mode="auto"))
    assert agent.restart_command(in_mode) == [
        "claude",
        "--resume",
        sid,
        "--permission-mode",
        "auto",
    ]
    bypassing = replace(s, activity=Activity(permission_mode="bypassPermissions"))
    assert agent.restart_command(bypassing) == ["claude", "--resume", sid]  # yours to turn on
    odd = replace(s, activity=Activity(permission_mode="--dangerously-skip-permissions"))
    assert agent.restart_command(odd) == ["claude", "--resume", sid]


def test_adapters_start_with_initial_prompt_and_read_only_flags() -> None:
    from caseback.agents.antigravity import AntigravityCLI
    from caseback.agents.codex import CodexCLI

    assert ClaudeCode().start_with(
        "/w", model="opus", name="audit", prompt="-review\0 this", read_only=True
    ) == ["claude", "--model=opus", "--name=audit", "--permission-mode=plan", "--", "-review this"]
    assert CodexCLI().start_with(
        "/w", model="gpt-5.3-codex", prompt="-review this", read_only=True
    ) == ["codex", "--model=gpt-5.3-codex", "--sandbox=read-only", "--", "-review this"]
    assert AntigravityCLI().start_with(
        "/w", model="gemini-4-neon", prompt="review this", read_only=True
    ) == ["agy", "--model=gemini-4-neon", "--mode=plan", "--prompt-interactive=review this"]


def test_a_prompt_with_bytes_that_werent_utf8_can_still_be_passed() -> None:
    from caseback.agents.base import clean_prompt, prompt_too_large

    escaped = b"fix \xff it".decode("utf-8", errors="surrogateescape")  # as argv gives it
    cleaned = clean_prompt(escaped)
    assert cleaned == "fix � it"
    assert not prompt_too_large(cleaned)
