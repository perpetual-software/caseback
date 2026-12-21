from __future__ import annotations

import json
import sqlite3
import stat
import subprocess
import sys
import threading
from dataclasses import replace
from pathlib import Path

import pytest

from caseback import ask, cli, config, events, gitdiff, launch, learning, teams, usage, worktrees
from caseback.model import (
    Activity,
    LimitWindow,
    Session,
    Snapshot,
    Status,
    Tokens,
    UsageLimits,
    WaitReason,
)
from caseback.ui.live import LiveView
from caseback.ui.text import Painter
from caseback.ui.tmux import (
    LAUNCH_OPTION,
    MARK,
    PARENT_OPTION,
    ROLE_OPTION,
    TEAM_OPTION,
    Pane,
    PaneState,
    Start,
    Tmux,
    move_into_tmux,
)
from caseback.ui.view import Context, TeamGroup, build
from test_route import StubAgent, lim

from conftest import NOW, Run, pane_format, wait_for

TEAM_HEX = "a" * 32
LEAD_KEY = "claude:lead-1"
MATE_KEY = "codex:mate-1"


def _session(
    agent: str = "claude",
    name: str = "Claude Code",
    sid: str = "lead-1",
    *,
    pid: int = 200,
    cwd: str = "/repo",
    status: Status = Status.BUSY,
    started_at: float = NOW - 60,
    last_prompt_at: float = NOW - 10,
    last_response_at: float = NOW - 20,
) -> Session:
    return Session(
        agent=agent,
        agent_name=name,
        session_id=sid,
        pid=pid,
        cwd=cwd,
        status=status,
        raw_status=status.value,
        alive=True,
        started_at=started_at,
        status_since=NOW - 10,
        activity=Activity(
            model_id="opus" if agent == "claude" else "gpt-6",
            last_prompt_at=last_prompt_at,
            last_response_at=last_response_at,
        ),
    )


def _fake_tmux(
    *,
    pane_lines: list[str],
    ttys: dict[int, str],
    pane_states: dict[str, PaneState] | None = None,
    server: str = "/tmp/tmux-501/default\t999",
    dashboard_panes: str = "",
    clients: str = "",
) -> Tmux:
    states = pane_states or {}

    def run(args: list[str]) -> str | None:
        out: str | None = ""
        if args[:2] == ["list-panes", "-a"]:
            out = dashboard_panes if f"#{{{MARK}}}" in args[-1] else "\n".join(pane_lines)
        elif args[:1] == ["list-clients"]:
            out = clients
        elif args[:2] == ["display-message", "-p"] and "#{socket_path}" in args[-1]:
            out = server
        elif args[:2] == ["display-message", "-p"] and "-t" in args:
            st = states.get(args[args.index("-t") + 1])
            if st is None:
                out = None
            else:
                dead = "1" if st.dead else "0"
                mode = "1" if st.in_mode else "0"
                off = "1" if st.input_off else "0"
                out = f"{st.tty}\t{st.pid}\t{dead}\t{mode}\t{off}\t1"
        return out

    return Tmux(run=run, ttys=lambda pids: {p: ttys[p] for p in pids if p in ttys})


def _pane_line(
    pane_id: str,
    tty: str,
    *,
    team: str = "",
    parent: str = "",
    role: str = "",
    launch: str = "",
) -> str:
    return f"{pane_id}\t$1\t@1\t{tty}\t0\twork\t{parent}\t{role}\t{launch}\t{team}"


# ── [teams] config validation ────────────────────────────────────────────────


def test_teams_config_defaults_and_valid_values(tmp_path: Path) -> None:
    default = config.load_config(tmp_path / "missing.toml")
    assert default.teams == config.TeamsConfig()
    assert not default.teams.enabled

    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        """
[teams]
enabled = true
max_agents = 6
max_depth = 1
cross_provider = false
approve_read_only = true
approve_writes = true
require_worktrees = false
"""
    )
    cfg = config.load_config(cfg_path)
    assert not cfg.warnings
    assert cfg.teams == config.TeamsConfig(
        enabled=True,
        max_agents=6,
        max_depth=1,
        cross_provider=False,
        approve_read_only=True,
        approve_writes=True,
        require_worktrees=False,
    )


@pytest.mark.parametrize(
    ("text", "expected_warning"),
    [
        ("teams = 1", "teams should be a table"),
        ("[teams]\nextra = 1", "[teams]: unknown key 'extra'"),
        ("[teams]\nenabled = 'yes'", "enabled should be true or false"),
        ("[teams]\nenabled = true\nmax_agents = 1", "max_agents should be an integer"),
        ("[teams]\nenabled = true\nmax_agents = true", "max_agents should be an integer"),
        ("[teams]\nenabled = true\nmax_agents = 99", "max_agents should be an integer"),
        ("[teams]\nenabled = true\nmax_depth = 2", "max_depth must be 1"),
        ("[teams]\nenabled = true\nmax_depth = 0", "max_depth must be 1"),
        ("[teams]\nenabled = true\nmax_depth = true", "max_depth must be 1"),
        (
            "[teams]\nenabled = true\napprove_writes = 'no'",
            "approve_writes should be true or false",
        ),
        (
            "[teams]\nenabled = true\nrequire_worktrees = 0",
            "require_worktrees should be true or false",
        ),
    ],
)
def test_teams_config_rejects_invalid_and_unsupported_values(
    tmp_path: Path, text: str, expected_warning: str
) -> None:
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(text)
    cfg = config.load_config(cfg_path)
    assert any(expected_warning in w for w in cfg.warnings), cfg.warnings
    assert cfg.teams.max_depth == 1
    assert 2 <= cfg.teams.max_agents <= config.MAX_TEAM_AGENTS


# ── Storage & concurrent slot reservations ───────────────────────────────────


def test_team_storage_permissions_and_slot_lifecycle(tmp_path: Path) -> None:
    lead = teams.LeadRecord(
        server="/tmp/tmux/default:999",
        pane="%1",
        tty="/dev/ttys001",
        root_pid=199,
        started_at=NOW - 60,
        session_key=LEAD_KEY,
        agent="claude",
        model="opus",
    )
    rec = teams.create_team(project_cwd=str(tmp_path), strategy="balanced", lead=lead, now=NOW)
    st_path = teams.state_path(rec.team_id)
    assert st_path.parent.stat().st_mode & 0o077 == 0
    assert st_path.stat().st_mode & 0o077 == 0

    snap = Snapshot(NOW, sessions=[_session(cwd=str(tmp_path))])
    m1, err = teams.reserve_slot(
        rec.team_id, role="code", agent="codex", max_agents=3, snap=snap, tmux=None, now=NOW
    )
    assert err == ""
    assert m1 is not None
    assert m1.member_id == "developer-1"

    m2, err = teams.reserve_slot(
        rec.team_id,
        role="explore",
        agent="antigravity",
        max_agents=3,
        snap=snap,
        tmux=None,
        now=NOW,
    )
    assert err == ""
    assert m2 is not None
    assert m2.member_id == "explorer-1"

    # Cap reached (Lead + 2 reserved = 3/3)
    m3, err = teams.reserve_slot(
        rec.team_id, role="review", agent="codex", max_agents=3, snap=snap, tmux=None, now=NOW
    )
    assert m3 is None
    assert "capacity reached" in err

    # Releasing frees the slot and next member gets stable next ID.
    assert teams.release_slot(rec.team_id, m1.member_id)
    m4, err = teams.reserve_slot(
        rec.team_id, role="code", agent="codex", max_agents=3, snap=snap, tmux=None, now=NOW
    )
    assert err == ""
    assert m4 is not None
    assert m4.member_id == "developer-2"

    # Expired reservations are automatically reaped.
    m5, err = teams.reserve_slot(
        rec.team_id,
        role="review",
        agent="antigravity",
        max_agents=2,
        snap=snap,
        tmux=None,
        now=NOW + teams.RESERVATION_TTL + 5,
    )
    assert err == ""
    assert m5 is not None
    assert m5.member_id == "reviewer-1"


def test_concurrent_reservations_cannot_claim_the_last_slot_twice(tmp_path: Path) -> None:
    lead = teams.LeadRecord(
        server="",
        pane="%1",
        tty="/dev/ttys001",
        root_pid=199,
        started_at=NOW,
        session_key=LEAD_KEY,
        agent="claude",
    )
    rec = teams.create_team(project_cwd=str(tmp_path), strategy="balanced", lead=lead, now=NOW)
    snap = Snapshot(NOW, sessions=[_session(cwd=str(tmp_path))])
    barrier = threading.Barrier(4)
    results: list[teams.MemberRecord | None] = []
    lock = threading.Lock()

    def worker() -> None:
        barrier.wait()
        member, _ = teams.reserve_slot(
            rec.team_id, role="explore", agent="codex", max_agents=2, snap=snap, tmux=None, now=NOW
        )
        with lock:
            results.append(member)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for th in threads:
        th.start()
    for th in threads:
        th.join(timeout=5)

    claimed = [r for r in results if r is not None]
    assert len(claimed) == 1


# ── Caller identity & Codex shared-server verification ───────────────────────


def test_caller_identity_requires_ancestry_or_verified_codex_shared_server(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    wt = tmp_path / "repo-caseback-abc"
    repo.mkdir()
    wt.mkdir()
    lead_claude = _session("claude", "Claude Code", "lead-1", pid=200, cwd=str(repo))
    lead_codex = _session("codex", "Codex CLI", "lead-cx", pid=300, cwd=str(repo))

    # 1. Direct PID ancestry is authoritative.
    c1 = teams.identify_caller(
        [lead_claude], my_pid=205, caller_cwd=str(repo), ancestors_of=lambda _: [204, 200, 100]
    )
    assert c1.via == "pid"
    assert c1.verified
    assert c1.session == lead_claude

    # 2. Environment-only fallback is NEVER sufficient to authorise a launch.
    c2 = teams.identify_caller(
        [lead_claude],
        my_pid=999,
        env_keys=[lead_claude.key],
        caller_cwd=str(repo),
        ancestors_of=lambda _: [500],
        args_of=lambda _: {500: ["zsh"]},
    )
    assert c2.via == "env"
    assert not c2.verified

    # 3. Codex shared server without CODEX_THREAD_ID fails closed (never human).
    host_args = {400: ["codex", "app-server"]}
    c3 = teams.identify_caller(
        [lead_codex],
        my_pid=450,
        env_keys=[],
        caller_cwd=str(repo),
        ancestors_of=lambda _: [449, 400],
        args_of=lambda _: host_args,
    )
    assert c3.via == "shared_server"
    assert not c3.verified

    # 4. Codex teammate in worktree spoofing Lead's CODEX_THREAD_ID is rejected by cwd.
    c4 = teams.identify_caller(
        [lead_codex],
        my_pid=450,
        env_keys=[lead_codex.key],
        caller_cwd=str(wt),
        ancestors_of=lambda _: [449, 400],
        args_of=lambda _: host_args,
        known_sessions={lead_codex.key: "held"},
    )
    assert c4.via == "shared_server"
    assert not c4.verified
    assert "working directory" in c4.reason

    # 5. Codex teammate spoofing an IDLE Lead is rejected.
    idle_codex = replace(
        lead_codex,
        status=Status.IDLE,
        activity=Activity(model_id="gpt-6", last_prompt_at=NOW - 30, last_response_at=NOW - 5),
    )
    c5 = teams.identify_caller(
        [idle_codex],
        my_pid=450,
        env_keys=[idle_codex.key],
        caller_cwd=str(repo),
        ancestors_of=lambda _: [449, 400],
        args_of=lambda _: host_args,
        known_sessions={idle_codex.key: "held"},
    )
    assert not c5.verified
    assert "not actively running" in c5.reason

    # 6. Uncertain Codex session-to-pane mapping is rejected.
    c6 = teams.identify_caller(
        [lead_codex],
        my_pid=450,
        env_keys=[lead_codex.key],
        caller_cwd=str(repo),
        ancestors_of=lambda _: [449, 400],
        args_of=lambda _: host_args,
        known_sessions={lead_codex.key: "guessed"},
    )
    assert not c6.verified
    assert "uncertain" in c6.reason

    # 7. Genuine busy Codex Lead in its repo with held certainty verifies cleanly.
    c7 = teams.identify_caller(
        [lead_codex],
        my_pid=450,
        env_keys=[lead_codex.key],
        caller_cwd=str(repo),
        ancestors_of=lambda _: [449, 400],
        args_of=lambda _: host_args,
        known_sessions={lead_codex.key: "held"},
    )
    assert c7.via == "shared_server"
    assert c7.verified
    assert c7.session == lead_codex


# ── Lead verification & tamper resistance ────────────────────────────────────


def test_verify_lead_rejects_teammates_malformed_tags_and_replaced_panes(tmp_path: Path) -> None:
    lead_s = _session("claude", "Claude Code", "lead-1", pid=200, cwd=str(tmp_path))
    mate_s = _session("codex", "Codex CLI", "mate-1", pid=300, cwd=str(tmp_path))
    snap = Snapshot(NOW, sessions=[lead_s, mate_s])
    cfg = config.RoutingConfig(teams=config.TeamsConfig(enabled=True))
    lead_rec = teams.LeadRecord(
        server="/tmp/tmux-501/default:999",
        pane="%1",
        tty="/dev/ttys001",
        root_pid=199,
        started_at=NOW - 60,
        session_key="",  # initially unbound; verify_lead binds it
        agent="claude",
    )
    team = teams.create_team(
        project_cwd=str(tmp_path), strategy="balanced", lead=lead_rec, team_id=TEAM_HEX, now=NOW
    )

    tmux = _fake_tmux(
        pane_lines=[
            _pane_line("%1", "/dev/ttys001", team=TEAM_HEX, role="lead"),
            _pane_line("%2", "/dev/ttys002", team=TEAM_HEX, parent=LEAD_KEY, role="code"),
        ],
        ttys={200: "/dev/ttys001", 300: "/dev/ttys002"},
        pane_states={
            "%1": PaneState("/dev/ttys001", 199, False, False, False, True),
            "%2": PaneState("/dev/ttys002", 299, False, False, False, True),
        },
    )
    tmux.refresh(snap.sessions)

    lead_caller = teams.CallerIdentity("pid", session=lead_s, verified=True)
    ok = teams.verify_lead(
        lead_caller,
        snap,
        tmux,
        cfg,
        is_descendant=lambda pid, root: (pid, root) == (200, 199),
        proc_start=lambda _: NOW - 60,
    )
    assert ok.ok
    assert ok.team is not None
    assert ok.team.lead.session_key == LEAD_KEY

    # Teammate is rejected (max_depth = 1).
    mate_caller = teams.CallerIdentity("pid", session=mate_s, verified=True)
    bad_mate = teams.verify_lead(mate_caller, snap, tmux, cfg)
    assert not bad_mate.ok
    assert bad_mate.error_code == "depth_exceeded"

    # Malformed @caseback-parent is rejected (never silently treated as empty/Lead).
    bad_parent_tmux = _fake_tmux(
        pane_lines=[_pane_line("%1", "/dev/ttys001", team=TEAM_HEX, parent="NOT A VALID KEY")],
        ttys={200: "/dev/ttys001"},
        pane_states={"%1": PaneState("/dev/ttys001", 199, False, False, False, True)},
    )
    bad_parent_tmux.refresh(snap.sessions)
    res = teams.verify_lead(lead_caller, snap, bad_parent_tmux, cfg)
    assert not res.ok
    assert res.error_code == "malformed_tags"

    # Replaced root process on pane is rejected.
    replaced_tmux = _fake_tmux(
        pane_lines=[_pane_line("%1", "/dev/ttys001", team=TEAM_HEX, role="lead")],
        ttys={200: "/dev/ttys001"},
        pane_states={"%1": PaneState("/dev/ttys001", 7777, False, False, False, True)},
    )
    replaced_tmux.refresh(snap.sessions)
    res2 = teams.verify_lead(lead_caller, snap, replaced_tmux, cfg)
    assert not res2.ok
    assert res2.error_code == "replaced_pane"

    # Mismatched tmux server is rejected.
    wrong_server = _fake_tmux(
        pane_lines=[_pane_line("%1", "/dev/ttys001", team=TEAM_HEX, role="lead")],
        ttys={200: "/dev/ttys001"},
        pane_states={"%1": PaneState("/dev/ttys001", 199, False, False, False, True)},
        server="/tmp/tmux-501/other\t888",
    )
    wrong_server.refresh(snap.sessions)
    res3 = teams.verify_lead(lead_caller, snap, wrong_server, cfg)
    assert not res3.ok
    assert res3.error_code == "wrong_server"
    assert team.team_id == TEAM_HEX


# ── Direct `caseback ask` loophole closed ────────────────────────────────────


def test_direct_caseback_ask_blocks_teammates_and_unverified_codex_but_allows_normal_sessions(
    tmp_path: Path,
) -> None:
    lead_s = _session("claude", "Claude Code", "lead-1", pid=200, cwd=str(tmp_path))
    mate_s = _session("codex", "Codex CLI", "mate-1", pid=300, cwd=str(tmp_path))
    normal_s = _session("claude", "Claude Code", "solo-1", pid=400, cwd=str(tmp_path))
    snap = Snapshot(NOW, sessions=[lead_s, mate_s, normal_s])

    lead_rec = teams.LeadRecord(
        server="", pane="%1", tty="/dev/ttys001", root_pid=199, started_at=NOW,
        session_key=lead_s.key, agent="claude",
    )  # fmt: skip
    team = teams.create_team(
        project_cwd=str(tmp_path), strategy="balanced", lead=lead_rec, team_id=TEAM_HEX, now=NOW
    )
    teams.reserve_slot(
        team.team_id, role="code", agent="codex", max_agents=4, snap=snap, tmux=None, now=NOW
    )

    tmux = _fake_tmux(
        pane_lines=[
            _pane_line("%1", "/dev/ttys001", team=TEAM_HEX, role="lead"),
            _pane_line("%2", "/dev/ttys002", team=TEAM_HEX, parent=lead_s.key, role="code"),
            _pane_line("%3", "/dev/ttys003"),
        ],
        ttys={200: "/dev/ttys001", 300: "/dev/ttys002", 400: "/dev/ttys003"},
    )
    tmux.refresh(snap.sessions)

    agents = [StubAgent("claude", "Claude Code"), StubAgent("codex", "Codex CLI")]

    # Teammate calling ask.ask() is refused.
    res_mate = ask.ask(
        agents,
        "sneak another agent",
        cwd=str(tmp_path),
        dry_run=True,
        tmux=tmux,
        load=lambda _: snap,
        which=str,
        my_pid=305,
        ancestors_of=lambda _: [300],
    )
    assert res_mate.exit_code == 1
    assert "max_depth = 1" in res_mate.reason

    # Team Lead calling ask.ask() directly is directed to caseback team delegate.
    res_lead = ask.ask(
        agents,
        "bypass team",
        cwd=str(tmp_path),
        dry_run=True,
        tmux=tmux,
        load=lambda _: snap,
        which=str,
        my_pid=205,
        ancestors_of=lambda _: [200],
    )
    assert res_lead.exit_code == 1
    assert "caseback team delegate" in res_lead.reason

    # Codex teammate stripping CODEX_THREAD_ID under codex app-server is blocked.
    res_spoof = ask.ask(
        agents,
        "stripped env",
        cwd=str(tmp_path),
        dry_run=True,
        tmux=tmux,
        load=lambda _: snap,
        which=str,
        my_pid=905,
        env_keys=[],
        ancestors_of=lambda _: [900],
        args_of=lambda _: {900: ["codex", "app-server"]},
    )
    assert res_spoof.exit_code == 1
    assert "cannot verify Codex caller" in res_spoof.reason

    # Ordinary non-team session retains normal caseback ask behaviour.
    res_normal = ask.ask(
        agents,
        "regular task",
        cwd=str(tmp_path),
        dry_run=True,
        tmux=tmux,
        load=lambda _: snap,
        which=str,
        my_pid=405,
        ancestors_of=lambda _: [400],
    )
    assert res_normal.exit_code == 0
    assert res_normal.status == "dry_run"


# ── Eligibility, routing, worktree, and approval enforcement ─────────────────


def test_plan_delegation_enforces_all_design_table_rules(tmp_path: Path) -> None:
    agents = [
        StubAgent("claude", "Claude Code"),
        StubAgent("codex", "Codex CLI"),
        StubAgent("antigravity", "Antigravity CLI"),
    ]
    lead = teams.LeadRecord(
        server="", pane="%1", tty="/dev/ttys001", root_pid=199, started_at=NOW,
        session_key=LEAD_KEY, agent="claude",
    )  # fmt: skip
    team = teams.create_team(
        project_cwd=str(tmp_path), strategy="balanced", lead=lead, team_id=TEAM_HEX, now=NOW
    )
    no_dash = _fake_tmux(pane_lines=[], ttys={})
    attached_dash = _fake_tmux(
        pane_lines=[],
        ttys={},
        dashboard_panes="%0\t$1\t0\t0.14.0",
        clients="/dev/ttys000\t$1",
    )
    snap = Snapshot(NOW, limits=[lim("claude", "Claude Code", 20), lim("codex", "Codex CLI", 25)])

    # 1. Only Claude allowed + Claude is Lead + cross_provider=True.
    only_claude = config.RoutingConfig(
        projects={tmp_path.resolve(): config.Project(allow=("claude",))},
        teams=config.TeamsConfig(enabled=True, cross_provider=True),
    )
    p1 = teams.plan_delegation(
        team, agents, snap, "investigate", role="explore", cfg=only_claude, tmux=no_dash, which=str
    )
    assert not p1.ok
    assert p1.error_code == "cross_provider_blocked"
    assert "permits only Claude Code" in p1.reason

    # 2. Provider at or above high_usage_percent is excluded with limiting window named.
    high_snap = Snapshot(
        NOW,
        limits=[
            lim("claude", "Claude Code", 10),
            lim("codex", "Codex CLI", 85, label="5h"),
            lim("antigravity", "Antigravity CLI", 92, label="week"),
        ],
    )
    cfg_on = config.RoutingConfig(teams=config.TeamsConfig(enabled=True))
    p2 = teams.plan_delegation(
        team, agents, high_snap, "investigate", role="explore", cfg=cfg_on, tmux=no_dash, which=str
    )
    assert not p2.ok
    assert p2.error_code == "no_eligible_provider"
    assert "5h at 85%" in p2.reason
    assert "week at 92%" in p2.reason

    # 3. Write outside a usable Git checkout fails before approval; read-only explore succeeds.
    p3_write = teams.plan_delegation(
        team,
        agents,
        snap,
        "implement webhooks",
        role="code",
        cfg=cfg_on,
        tmux=no_dash,
        which=str,
        plan_worktree=lambda _: (_ for _ in ()).throw(
            worktrees.WorktreeError("not a git repository")
        ),
    )
    assert not p3_write.ok
    assert p3_write.error_code == "worktree_required"
    assert "committed Git checkout" in p3_write.reason
    assert "read-only" in p3_write.reason

    p3_explore = teams.plan_delegation(
        team, agents, snap, "investigate", role="explore", cfg=cfg_on, tmux=no_dash, which=str
    )
    assert p3_explore.ok
    assert p3_explore.effective_read_only
    assert not p3_explore.needs_approval
    assert p3_explore.candidate is not None
    assert p3_explore.candidate.agent != "claude"

    # 4. Write approval fails immediately without attached dashboard, and fails closed in Phase 1.
    fake_tree = worktrees.Worktree(
        tmp_path, tmp_path / "wt", tmp_path / "wt", "caseback/abc12", "1234567890abcdef"
    )
    p4_nodash = teams.plan_delegation(
        team,
        agents,
        snap,
        "implement webhooks",
        role="code",
        cfg=cfg_on,
        tmux=no_dash,
        which=str,
        plan_worktree=lambda _: fake_tree,
    )
    assert not p4_nodash.ok
    assert p4_nodash.error_code == "dashboard_required"

    p4_phase1 = teams.plan_delegation(
        team,
        agents,
        snap,
        "implement webhooks",
        role="code",
        cfg=cfg_on,
        tmux=attached_dash,
        which=str,
        plan_worktree=lambda _: fake_tree,
    )
    assert not p4_phase1.ok
    assert p4_phase1.error_code == "approval_ui_unavailable"

    # 5. Read-only Lead strictly enforces read-only on teammates even for role="code".
    ro_team = replace(team, read_only=True)
    p5 = teams.plan_delegation(
        ro_team, agents, snap, "check code", role="code", cfg=cfg_on, tmux=no_dash, which=str
    )
    assert p5.ok
    assert p5.effective_read_only
    assert p5.worktree is None


def _init_git_worktree(tmp_path: Path, branch: str = "caseback/dev1") -> tuple[Path, Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    for cmd in (
        ["git", "-C", str(repo), "init"],
        ["git", "-C", str(repo), "config", "user.email", "t@example.com"],
        ["git", "-C", str(repo), "config", "user.name", "T"],
    ):
        subprocess.run(cmd, capture_output=True, text=True, check=True)
    (repo / "app.py").write_text("x = 1\n")
    subprocess.run(["git", "-C", str(repo), "add", "app.py"], capture_output=True, check=True)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-m", "init"], capture_output=True, check=True
    )
    base = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    wt = tmp_path / "wt"
    subprocess.run(
        ["git", "-C", str(repo), "worktree", "add", "-b", branch, str(wt), "HEAD"],
        capture_output=True,
        check=True,
    )
    return repo, wt.resolve(), base


def test_plan_review_excludes_author_and_lead_never_silently_falls_back(tmp_path: Path) -> None:
    repo, wt, _ = _init_git_worktree(tmp_path)
    lead = teams.LeadRecord(
        server="", pane="%1", tty="/dev/ttys001", root_pid=199, started_at=NOW,
        session_key=LEAD_KEY, agent="claude",
    )  # fmt: skip
    team = teams.create_team(
        project_cwd=str(repo), strategy="balanced", lead=lead, team_id=TEAM_HEX, now=NOW
    )
    team.members.append(
        teams.MemberRecord(
            member_id="developer-1",
            role="code",
            agent="codex",
            status="running",
            worktree_path=str(wt),
            branch="caseback/dev1",
        )
    )
    cfg = config.RoutingConfig(teams=config.TeamsConfig(enabled=True, cross_provider=True))
    tmux = _fake_tmux(pane_lines=[], ttys={})
    snap = Snapshot(NOW)

    # With only Claude (Lead) and Codex (Author), no independent reviewer exists.
    two = [StubAgent("claude", "Claude Code"), StubAgent("codex", "Codex CLI")]
    no_rev = teams.plan_review(team, "developer-1", two, snap, cfg=cfg, tmux=tmux, which=str)
    assert not no_rev.ok
    assert no_rev.error_code == "no_independent_reviewer"
    assert "authoring provider" in no_rev.reason
    assert "Lead provider" in no_rev.reason

    # Adding Antigravity enables independent review in developer-1's exact checkout.
    three = [*two, StubAgent("antigravity", "Antigravity CLI")]
    ok_rev = teams.plan_review(team, "developer-1", three, snap, cfg=cfg, tmux=tmux, which=str)
    assert ok_rev.ok
    assert ok_rev.effective_read_only
    assert ok_rev.cwd == str(wt)
    assert ok_rev.candidate is not None
    assert ok_rev.candidate.agent == "antigravity"


def test_approval_request_is_single_consumer_and_fingerprint_bound(tmp_path: Path) -> None:
    lead = teams.LeadRecord(
        server="", pane="%1", tty="/dev/ttys001", root_pid=199, started_at=NOW,
        session_key=LEAD_KEY, agent="claude",
    )  # fmt: skip
    team = teams.create_team(
        project_cwd=str(tmp_path), strategy="balanced", lead=lead, team_id=TEAM_HEX, now=NOW
    )
    req = teams.create_approval(
        team_id=team.team_id,
        member_id="developer-1",
        role="code",
        agent="codex",
        agent_name="Codex CLI",
        model="gpt-6",
        effort="high",
        read_only=False,
        cwd=str(tmp_path),
        worktree_path=str(tmp_path / "wt"),
        branch="caseback/abc",
        prompt="Implement webhooks",
        reason="most headroom",
        now=NOW,
        timeout=60,
    )
    decided, err = teams.decide_approval(
        team.team_id, req.request_id, decision="approved", consumer_id="dash-1", now=NOW + 5
    )
    assert err == ""
    assert decided is not None

    # Second dashboard cannot re-consume the request.
    again, err2 = teams.decide_approval(
        team.team_id, req.request_id, decision="denied", consumer_id="dash-2", now=NOW + 6
    )
    assert again is None
    assert "already approved" in err2

    # Valid verification passes; changed fingerprint, timeout, lost dashboard, or dead Lead fail.
    assert (
        teams.verify_approval(
            decided, req.fingerprint, now=NOW + 10, dashboard_attached=True, lead_alive=True
        )
        == ""
    )
    changed_fp = teams.request_fingerprint(
        team_id=team.team_id,
        role="code",
        agent="codex",
        model="gpt-6",
        effort="high",
        read_only=False,
        cwd=str(tmp_path),
        worktree_path=str(tmp_path / "wt"),
        branch="caseback/abc",
        prompt="Different prompt",
    )
    assert "changed" in teams.verify_approval(
        decided, changed_fp, now=NOW + 10, dashboard_attached=True, lead_alive=True
    )
    assert "expired" in teams.verify_approval(
        decided, req.fingerprint, now=NOW + 61, dashboard_attached=True, lead_alive=True
    )
    assert "dashboard" in teams.verify_approval(
        decided, req.fingerprint, now=NOW + 10, dashboard_attached=False, lead_alive=True
    )
    assert "Lead" in teams.verify_approval(
        decided, req.fingerprint, now=NOW + 10, dashboard_attached=True, lead_alive=False
    )


# ── Tmux helpers & CLI scaffold ──────────────────────────────────────────────


def test_tmux_team_tags_and_attached_dashboard_detection() -> None:
    calls: list[list[str]] = []

    def run(args: list[str]) -> str | None:
        calls.append(args)
        if args[:2] == ["list-panes", "-a"] and MARK in args[-1]:
            return "%0\t$1\t0\t0.14.0\n%9\t$2\t1\t0.14.0"
        if args[:1] == ["list-clients"]:
            return "/dev/ttys000\t$2"  # attached only to $2, whose dashboard pane is dead!
        return ""

    tmux = Tmux(run=run)
    tmux.tag_pane("%1", parent=LEAD_KEY, role="code", team=TEAM_HEX)
    assert calls == [
        ["set-option", "-p", "-t", "%1", PARENT_OPTION, LEAD_KEY],
        ["set-option", "-p", "-t", "%1", ROLE_OPTION, "code"],
        ["set-option", "-p", "-t", "%1", TEAM_OPTION, TEAM_HEX],
    ]
    assert not tmux.has_attached_dashboard()

    live_dash = _fake_tmux(
        pane_lines=[],
        ttys={},
        dashboard_panes="%0\t$1\t0\t0.14.0",
        clients="/dev/ttys000\t$1",
    )
    assert live_dash.has_attached_dashboard()
    assert Start("claude", "/", team=TEAM_HEX).team == TEAM_HEX
    assert Pane("%1", "$1", "@1", "/dev/ttys001").id == "%1"
    assert LAUNCH_OPTION == "@caseback-launch"


def test_cli_team_command_reports_disabled_in_versioned_json(
    capsys: pytest.CaptureFixture[str],
) -> None:
    code = cli.main(["team", "delegate", "--json", "Investigate billing"])
    assert code == 1
    data = json.loads(capsys.readouterr().out)
    assert data["schema_version"] == teams.SCHEMA_VERSION
    assert data["ok"] is False
    assert data["error"] == "teams_disabled"


# ── Phase 2: Async launch, status, verified result & bounded waits ───────────


def test_async_delegate_launches_hidden_pane_and_releases_slot_on_failure(tmp_path: Path) -> None:
    agents = [
        StubAgent("claude", "Claude Code"),
        StubAgent("codex", "Codex CLI"),
        StubAgent("antigravity", "Antigravity CLI"),
    ]
    lead = teams.LeadRecord(
        server="", pane="%1", tty="/dev/ttys001", root_pid=199, started_at=NOW,
        session_key=LEAD_KEY, agent="claude",
    )  # fmt: skip
    team = teams.create_team(
        project_cwd=str(tmp_path), strategy="balanced", lead=lead, team_id=TEAM_HEX, now=NOW
    )
    cfg = config.RoutingConfig(teams=config.TeamsConfig(enabled=True, max_agents=2))
    snap = Snapshot(NOW, sessions=[_session(cwd=str(tmp_path))])

    launched_calls: list[list[str]] = []

    def ok_run(args: list[str]) -> str | None:
        launched_calls.append(args)
        if args[:1] in (["new-window"], ["new-session"]):
            return "%7\t$1\t@7\t/dev/ttys007\t777"
        if args[:2] == ["display-message", "-p"] and "#{pane_pid}" in args[-1]:
            return "0\t777"
        return ""

    tmux = Tmux(run=ok_run)
    res = teams.delegate(
        team,
        agents,
        snap,
        "Investigate billing",
        role="explore",
        cfg=cfg,
        tmux=tmux,
        now=NOW,
        which=str,
    )
    assert res.ok
    assert res.status == "launched"
    assert res.member_id == "explorer-1"
    assert res.pane_id == "%7"
    assert res.effective_read_only if hasattr(res, "effective_read_only") else res.read_only
    assert any(TEAM_OPTION in c and TEAM_HEX in c for c in launched_calls)
    assert any(PARENT_OPTION in c and LEAD_KEY in c for c in launched_calls)
    assert any(ROLE_OPTION in c and "explore" in c for c in launched_calls)

    # Team cap (2/2: Lead + explorer-1) now blocks a second delegation.
    res_full = teams.delegate(
        team,
        agents,
        snap,
        "Another task",
        role="explore",
        cfg=cfg,
        tmux=tmux,
        now=NOW,
        which=str,
    )
    assert not res_full.ok
    assert res_full.error_code == "capacity_reached"

    # If tmux launch fails, the slot reservation is released cleanly.
    team2 = teams.create_team(project_cwd=str(tmp_path), strategy="balanced", lead=lead, now=NOW)
    failing_tmux = Tmux(run=lambda args: None)
    res_fail = teams.delegate(
        team2,
        agents,
        snap,
        "Investigate billing",
        role="explore",
        cfg=cfg,
        tmux=failing_tmux,
        now=NOW,
        which=str,
    )
    assert not res_fail.ok
    assert res_fail.error_code == "tmux_launch_failed"
    loaded = teams.load_team(team2.team_id)
    assert loaded is not None
    assert loaded.members[0].status == "failed"
    assert teams.active_slots(loaded, snap, failing_tmux, now=NOW) == 1


def test_async_review_launches_independent_reviewer_in_worktree(tmp_path: Path) -> None:
    repo, wt, base = _init_git_worktree(tmp_path)
    (repo / "lead-only.txt").write_text("unrelated")
    (wt / "app.py").write_text("x = 2\n")
    (wt / "review-only.txt").write_text("review this")
    lead = teams.LeadRecord(
        server="", pane="%1", tty="/dev/ttys001", root_pid=199, started_at=NOW,
        session_key=LEAD_KEY, agent="claude",
    )  # fmt: skip
    team = teams.create_team(
        project_cwd=str(repo), strategy="balanced", lead=lead, team_id=TEAM_HEX, now=NOW
    )
    m, _ = teams.reserve_slot(
        team.team_id,
        role="code",
        agent="codex",
        max_agents=4,
        snap=Snapshot(NOW),
        tmux=None,
        now=NOW,
    )
    assert m is not None
    teams.activate_member(
        team.team_id,
        m.member_id,
        pane="%5",
        tty="/dev/ttys005",
        root_pid=555,
        started_at=NOW,
        prompt_marker="[caseback team developer-1 abc123]",
        worktree_path=str(wt),
        branch="caseback/dev1",
        base_commit=base,
    )
    reloaded = teams.load_team(team.team_id)
    assert reloaded is not None
    agents = [
        StubAgent("claude", "Claude Code"),
        StubAgent("codex", "Codex CLI"),
        StubAgent("antigravity", "Antigravity CLI"),
    ]
    cfg = config.RoutingConfig(teams=config.TeamsConfig(enabled=True, cross_provider=True))

    def run(args: list[str]) -> str:
        if args[0] in ("new-window", "new-session"):
            return "%8\t$1\t@8\t/dev/ttys008\t888"
        if args[0] == "display-message" and "#{pane_pid}" in args[-1]:
            return "0\t888"
        return ""

    tmux = Tmux(run=run)
    res = teams.review(
        reloaded,
        "developer-1",
        agents,
        Snapshot(NOW),
        cfg=cfg,
        tmux=tmux,
        now=NOW,
        which=str,
    )
    assert res.ok
    assert res.status == "launched"
    assert res.member_id == "reviewer-1"
    assert res.agent == "antigravity"
    assert res.cwd == str(wt)
    assert res.read_only
    result = teams.member_result(team.team_id, res.member_id, load=Snapshot, tmux=tmux)
    assert result.ok
    assert result.to_dict()["worktree"] == {
        "path": str(wt),
        "branch": "caseback/dev1",
        "base_commit": base,
    }
    assert result.diff is not None
    assert result.diff.files == {"app.py": (1, 1)}
    assert result.diff.new == ("review-only.txt",)


def test_verified_result_blocks_interim_superseded_and_replaced_panes_and_freezes_reply(
    tmp_path: Path,
) -> None:
    lead = teams.LeadRecord(
        server="", pane="%1", tty="/dev/ttys001", root_pid=199, started_at=NOW,
        session_key=LEAD_KEY, agent="claude",
    )  # fmt: skip
    team = teams.create_team(
        project_cwd=str(tmp_path), strategy="balanced", lead=lead, team_id=TEAM_HEX, now=NOW
    )
    m, _ = teams.reserve_slot(
        team.team_id,
        role="explore",
        agent="codex",
        max_agents=4,
        snap=Snapshot(NOW),
        tmux=None,
        now=NOW,
    )
    assert m is not None
    marker = "[caseback team explorer-1 dead01]"
    teams.activate_member(
        team.team_id,
        m.member_id,
        pane="%7",
        tty="/dev/ttys007",
        root_pid=777,
        started_at=NOW,
        prompt_marker=marker,
        worktree_path=str(tmp_path),
        branch="caseback/exp1",
        base_commit="abcdef1",
    )

    pane_pid = 777
    ttys = {780: "/dev/ttys007"}

    def run(args: list[str]) -> str | None:
        if args[:2] == ["list-panes", "-a"]:
            return _pane_line("%7", "/dev/ttys007", team=TEAM_HEX, parent=LEAD_KEY, role="explore")
        if args[:2] == ["display-message", "-p"] and "#{pane_pid}" in args[-1]:
            return f"0\t{pane_pid}"
        return ""

    tmux = Tmux(run=run, ttys=lambda pids: {p: ttys[p] for p in pids if p in ttys})
    fake_diff = gitdiff.Changes(files={"a.py": (5, 1)}, new=("b.py",), at=NOW)

    # 1. Busy with interim text -> response MUST remain empty!
    busy_s = Session(
        "codex",
        "Codex CLI",
        "exp-sid",
        780,
        str(tmp_path),
        Status.BUSY,
        "busy",
        True,
        NOW + 1,
        NOW + 2,
        activity=Activity(
            model_id="gpt-6",
            last_prompt=f"{marker} Investigate billing",
            last_prompt_at=NOW + 2,
            last_response="Interim progress...",
            last_response_at=NOW + 3,
        ),
    )
    r_busy = teams.member_result(
        team.team_id,
        "explorer-1",
        load=lambda _: Snapshot(NOW + 4, [busy_s]),
        tmux=tmux,
        is_descendant=lambda pid, root: (pid, root) == (780, 777),
        diff_reader=lambda f, b: fake_diff,
    )
    assert r_busy.ok
    assert r_busy.status == "busy"
    assert r_busy.response == ""
    assert r_busy.session_key == "codex:exp-sid"
    assert r_busy.diff == fake_diff

    # 2. Clean IDLE completion freezes the verified final reply.
    done_s = replace(
        busy_s,
        status=Status.IDLE,
        activity=Activity(
            model_id="gpt-6",
            last_prompt=f"{marker} Investigate billing",
            last_prompt_at=NOW + 2,
            last_response="Found Stripe billing hooks.",
            last_response_at=NOW + 10,
        ),
    )
    r_done = teams.member_result(
        team.team_id,
        "explorer-1",
        load=lambda _: Snapshot(NOW + 11, [done_s]),
        tmux=tmux,
        is_descendant=lambda pid, root: (pid, root) == (780, 777),
        diff_reader=lambda f, b: fake_diff,
    )
    assert r_done.ok
    assert r_done.status == "done"
    assert r_done.response == "Found Stripe billing hooks."

    # 3. A later follow-up message + reply NEVER overwrites the frozen delegated answer.
    followup_s = replace(
        done_s,
        activity=Activity(
            model_id="gpt-6",
            last_prompt="[caseback message aaa111] Follow-up question",
            last_prompt_at=NOW + 20,
            last_response="Follow-up answer",
            last_response_at=NOW + 25,
        ),
    )
    r_after = teams.member_result(
        team.team_id,
        "explorer-1",
        load=lambda _: Snapshot(NOW + 26, [followup_s]),
        tmux=tmux,
        is_descendant=lambda pid, root: (pid, root) == (780, 777),
        diff_reader=lambda f, b: fake_diff,
    )
    assert r_after.status == "done"
    assert r_after.response == "Found Stripe billing hooks."

    # 4. Superseded prompt before completion fails instead of adopting the later reply.
    m2, _ = teams.reserve_slot(
        team.team_id,
        role="explore",
        agent="codex",
        max_agents=4,
        snap=Snapshot(NOW),
        tmux=None,
        now=NOW,
    )
    assert m2 is not None
    teams.activate_member(
        team.team_id,
        m2.member_id,
        pane="%7",
        tty="/dev/ttys007",
        root_pid=777,
        started_at=NOW,
        prompt_marker="[caseback team explorer-2 beef02]",
    )
    r_sup = teams.member_result(
        team.team_id,
        "explorer-2",
        load=lambda _: Snapshot(NOW + 30, [followup_s]),
        tmux=tmux,
        is_descendant=lambda pid, root: (pid, root) == (780, 777),
        diff_reader=lambda f, b: None,
    )
    assert not r_sup.ok
    assert r_sup.status == "failed"
    assert r_sup.response == ""
    assert "superseded" in r_sup.reason

    # 5. Pane replacement fails and never returns a reply.
    m3, _ = teams.reserve_slot(
        team.team_id,
        role="explore",
        agent="codex",
        max_agents=4,
        snap=Snapshot(NOW),
        tmux=None,
        now=NOW,
    )
    assert m3 is not None
    teams.activate_member(
        team.team_id,
        m3.member_id,
        pane="%7",
        tty="/dev/ttys007",
        root_pid=777,
        started_at=NOW,
        prompt_marker="[caseback team explorer-3 cafe03]",
    )
    pane_pid = 9999  # pane was replaced by another process!
    r_rep = teams.member_result(
        team.team_id,
        "explorer-3",
        load=lambda _: Snapshot(NOW + 31, [done_s]),
        tmux=tmux,
        is_descendant=lambda pid, root: True,
        diff_reader=lambda f, b: None,
    )
    assert not r_rep.ok
    assert r_rep.status == "failed"
    assert r_rep.response == ""
    assert "replaced" in r_rep.reason


def test_member_result_wait_reports_needs_input_finishes_and_times_out_124(tmp_path: Path) -> None:
    lead = teams.LeadRecord(
        server="", pane="%1", tty="/dev/ttys001", root_pid=199, started_at=NOW,
        session_key=LEAD_KEY, agent="claude",
    )  # fmt: skip
    team = teams.create_team(
        project_cwd=str(tmp_path), strategy="balanced", lead=lead, team_id=TEAM_HEX, now=NOW
    )
    m, _ = teams.reserve_slot(
        team.team_id,
        role="explore",
        agent="codex",
        max_agents=4,
        snap=Snapshot(NOW),
        tmux=None,
        now=NOW,
    )
    assert m is not None
    marker = "[caseback team explorer-1 112233]"
    teams.activate_member(
        team.team_id,
        m.member_id,
        pane="%7",
        tty="/dev/ttys007",
        root_pid=777,
        started_at=NOW,
        prompt_marker=marker,
    )
    tmux = Tmux(
        run=lambda args: (
            "0\t777" if args[:2] == ["display-message", "-p"] and "#{pane_pid}" in args[-1] else ""
        ),
        ttys=lambda pids: {780: "/dev/ttys007"},
    )
    waiting_s = Session(
        "codex",
        "Codex CLI",
        "exp-1",
        780,
        str(tmp_path),
        Status.WAITING,
        "waiting",
        True,
        NOW + 1,
        NOW + 2,
        waiting_for=WaitReason.PERMISSION,
        activity=Activity(
            model_id="gpt-6",
            last_prompt=f"{marker} Check billing",
            last_prompt_at=NOW + 2,
            waiting_on="Run pytest",
        ),
    )
    done_s = replace(
        waiting_s,
        status=Status.IDLE,
        waiting_for=None,
        activity=Activity(
            model_id="gpt-6",
            last_prompt=f"{marker} Check billing",
            last_prompt_at=NOW + 2,
            last_response="Billing uses Stripe v14.",
            last_response_at=NOW + 5,
        ),
    )

    # First test timeout (exit code 124) while stuck waiting.
    notes: list[str] = []
    r_to = teams.member_result(
        team.team_id,
        "explorer-1",
        load=lambda at: Snapshot(at, [waiting_s]),
        tmux=tmux,
        wait=True,
        timeout=0.05,
        interval=0.2,
        on_status=notes.append,
        is_descendant=lambda pid, root: (pid, root) == (780, 777),
        diff_reader=lambda f, b: None,
    )
    assert r_to.exit_code == events.TIMED_OUT
    assert r_to.status == "timed_out"
    assert r_to.needs_input
    assert any("waiting on you" in n for n in notes)

    # Next test wait completing cleanly on the second snapshot.
    snaps = iter([Snapshot(NOW + 2, [waiting_s]), Snapshot(NOW + 6, [done_s])])
    r_ok = teams.member_result(
        team.team_id,
        "explorer-1",
        load=lambda at: next(snaps, Snapshot(at, [done_s])),
        tmux=tmux,
        wait=True,
        timeout=5.0,
        interval=0.2,
        is_descendant=lambda pid, root: (pid, root) == (780, 777),
        diff_reader=lambda f, b: None,
    )
    assert r_ok.ok
    assert r_ok.exit_code == 0
    assert r_ok.status == "done"
    assert r_ok.response == "Billing uses Stripe v14."

    # Verify team_status JSON shape.
    reloaded = teams.load_team(team.team_id)
    assert reloaded is not None
    status = teams.team_status(
        reloaded,
        Snapshot(NOW + 7, [_session(cwd=str(tmp_path)), done_s]),
        tmux,
        is_descendant=lambda pid, root: (pid, root) == (780, 777),
    )
    payload = status.to_dict()
    assert payload["schema_version"] == teams.SCHEMA_VERSION
    assert payload["members"][0]["state"] == "done"
    assert payload["waiting_for_result"] == []


def test_gitdiff_read_supports_base_commit_with_committed_and_untracked_files(
    tmp_path: Path,
) -> None:
    def git(*args: str) -> str:
        res = subprocess.run(
            ["git", "-C", str(tmp_path), *args],
            capture_output=True,
            text=True,
            check=True,
        )
        return res.stdout.strip()

    git("init")
    git("config", "user.email", "test@example.com")
    git("config", "user.name", "Test")
    (tmp_path / "a.txt").write_text("one\n")
    git("add", "a.txt")
    git("commit", "-m", "base")
    base = git("rev-parse", "HEAD")

    # Commit a change on top of base AND add an untracked file.
    (tmp_path / "a.txt").write_text("one\ntwo\nthree\n")
    git("add", "a.txt")
    git("commit", "-m", "work")
    (tmp_path / "extra.txt").write_text("new\n")

    against_head = gitdiff.read(str(tmp_path))
    assert against_head is not None
    assert against_head.files == {}
    assert against_head.new == ("extra.txt",)

    against_base = gitdiff.read(str(tmp_path), base=base)
    assert against_base is not None
    assert against_base.files == {"a.txt": (2, 0)}
    assert against_base.new == ("extra.txt",)


def test_cli_team_status_and_result_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    lead = teams.LeadRecord(
        server="", pane="%1", tty="/dev/ttys001", root_pid=199, started_at=NOW,
        session_key=LEAD_KEY, agent="claude",
    )  # fmt: skip
    team = teams.create_team(
        project_cwd=str(tmp_path), strategy="balanced", lead=lead, team_id=TEAM_HEX, now=NOW
    )
    m, _ = teams.reserve_slot(
        team.team_id,
        role="explore",
        agent="codex",
        max_agents=4,
        snap=Snapshot(NOW),
        tmux=None,
        now=NOW,
    )
    assert m is not None
    teams.activate_member(
        team.team_id,
        m.member_id,
        pane="%7",
        tty="/dev/ttys007",
        root_pid=777,
        started_at=NOW,
        prompt_marker="[caseback team explorer-1 aabbcc]",
    )
    monkeypatch.setattr("caseback.cli.shutil.which", lambda name: f"/bin/{name}")
    monkeypatch.setattr(cli, "watched_agents", lambda args, home: ([], {}))
    monkeypatch.setattr(
        cli, "gather", lambda agents, now, problems, routing=None: Snapshot(now, [])
    )
    monkeypatch.setattr(
        cli,
        "Tmux",
        lambda: Tmux(
            run=lambda args: (
                "0\t777"
                if args[:2] == ["display-message", "-p"] and "#{pane_pid}" in args[-1]
                else ""
            )
        ),
    )

    assert cli.main(["team", "status", "--team", TEAM_HEX, "--json"]) == 0
    st = json.loads(capsys.readouterr().out)
    assert st["ok"] is True
    assert st["team_id"] == TEAM_HEX
    assert st["members"][0]["member_id"] == "explorer-1"
    assert st["members"][0]["state"] == "starting"
    assert st["waiting_for_result"] == ["explorer-1"]

    assert cli.main(["team", "result", "--team", TEAM_HEX, "--json", "explorer-1"]) == 0
    res = json.loads(capsys.readouterr().out)
    assert res["ok"] is True
    assert res["member_id"] == "explorer-1"
    assert res["status"] == "starting"
    assert res["response"] == ""

    with pytest.raises(SystemExit) as exc:
        cli.main(["team", "result", "--timeout", "10", "explorer-1"])
    assert exc.value.code == 2


# ── Phase 3: Lead brief, companion skill & private shared notes ──────────────


def test_available_teammates_and_lead_brief_reflect_policy_and_headroom(tmp_path: Path) -> None:
    agents = [
        StubAgent("claude", "Claude Code"),
        StubAgent("codex", "Codex CLI"),
        StubAgent("antigravity", "Antigravity CLI"),
    ]
    cfg = config.RoutingConfig(
        providers={
            "codex": config.ProviderConfig(model="gpt-6.3"),
            "antigravity": config.ProviderConfig(model="gemini-neon"),
        },
        projects={tmp_path / "restricted": config.Project(allow=("claude", "codex"))},
        teams=config.TeamsConfig(enabled=True, max_agents=4, cross_provider=True),
    )
    snap = Snapshot(
        NOW,
        limits=[
            lim("codex", "5h", 29.0),
            lim("antigravity", "5h", 95.0),
        ],
    )
    peers = teams.available_teammates(
        "claude", str(tmp_path), agents, snap, cfg, now=NOW, which=str
    )
    assert [p.agent for p in peers] == ["codex", "antigravity"]
    assert peers[0].remaining_percent == 71.0
    assert peers[0].blocked_reason == ""
    assert peers[1].remaining_percent == 5.0
    assert "high" in peers[1].blocked_reason

    restricted_peers = teams.available_teammates(
        "claude", str(tmp_path / "restricted"), agents, snap, cfg, now=NOW, which=str
    )
    assert [p.agent for p in restricted_peers] == ["codex"]

    brief = teams.lead_brief(
        team_id=TEAM_HEX,
        lead_agent="claude",
        project_cwd=str(tmp_path),
        strategy="balanced",
        read_only=False,
        cfg=cfg,
        agents=agents,
        snap=snap,
        task="Implement Stripe subscriptions\x1b[31m",
        now=NOW,
        which=str,
    )
    assert f"team {TEAM_HEX[:8]}" in brief
    assert "Codex CLI (gpt-6.3) 71% left" in brief
    assert "Antigravity CLI" not in brief  # excluded from eligible list because at 95%
    assert "caseback team delegate" in brief
    assert "Do not call `caseback ask` directly" in brief
    assert "Task: Implement Stripe subscriptions" in brief
    assert "\x1b" not in brief


def test_install_team_skill_is_idempotent_and_refuses_symlinks_or_edits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))

    assert cli.main(["team", "install-skill"]) == 0
    out = capsys.readouterr().out.strip().splitlines()
    assert len(out) == 2
    for raw in out:
        p = Path(raw)
        assert p.is_file()
        assert "caseback team delegate" in p.read_text()

    # Running a second time with identical contents is idempotent.
    assert teams.install_team_skill() == [Path(r) for r in out]

    # Modified file is refused rather than overwritten.
    Path(out[0]).write_text("custom edits")
    with pytest.raises(FileExistsError):
        teams.install_team_skill()

    # Symlink target is also refused.
    Path(out[0]).unlink()
    target = tmp_path / "other.md"
    target.write_text("elsewhere")
    Path(out[0]).symlink_to(target)
    with pytest.raises(FileExistsError):
        teams.install_team_skill()


def test_team_notes_are_private_cleaned_bounded_and_accessible_via_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    lead = teams.LeadRecord(
        server="", pane="%1", tty="/dev/ttys001", root_pid=199, started_at=NOW,
        session_key=LEAD_KEY, agent="claude",
    )  # fmt: skip
    team = teams.create_team(
        project_cwd=str(tmp_path), strategy="balanced", lead=lead, team_id=TEAM_HEX, now=NOW
    )
    note, err = teams.add_note(
        team.team_id, author="lead", text="Found billing hooks\x1b[31m in app/stripe.py", now=NOW
    )
    assert err == ""
    assert note is not None
    assert note.text == "Found billing hooks in app/stripe.py"
    mode = stat.S_IMODE(teams.notes_path(team.team_id).stat().st_mode)
    assert mode == 0o600

    monkeypatch.setattr("caseback.cli.shutil.which", lambda name: f"/bin/{name}")
    monkeypatch.setattr(cli, "watched_agents", lambda args, home: ([], {}))
    monkeypatch.setattr(
        cli, "gather", lambda agents, now, problems, routing=None: Snapshot(now, [])
    )
    monkeypatch.setattr(cli, "Tmux", lambda: Tmux(run=lambda args: ""))

    assert cli.main(["team", "note", "--team", TEAM_HEX, "--json", "Webhooks use HMAC-SHA256"]) == 0
    added = json.loads(capsys.readouterr().out)
    assert added["ok"] is True
    assert added["note"]["author"] == "terminal"
    assert added["note"]["text"] == "Webhooks use HMAC-SHA256"

    assert cli.main(["team", "note", "--team", TEAM_HEX, "--list", "--json"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert [n["text"] for n in listed["notes"]] == [
        "Found billing hooks in app/stripe.py",
        "Webhooks use HMAC-SHA256",
    ]
    assert cli.main(["team", "status", "--team", TEAM_HEX, "--json"]) == 0
    st = json.loads(capsys.readouterr().out)
    assert st["notes_count"] == 2


# ── Phase 4: Worktree handback, review enrichment & delegation accounting ────


def test_review_verifies_checkout_ownership_and_enriches_prompt(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    other = tmp_path / "other"
    repo.mkdir()
    other.mkdir()

    def git(cwd: Path, *args: str) -> str:
        res = subprocess.run(
            ["git", "-C", str(cwd), *args],
            capture_output=True,
            text=True,
            check=True,
        )
        return res.stdout.strip()

    for r in (repo, other):
        git(r, "init")
        git(r, "config", "user.email", "t@example.com")
        git(r, "config", "user.name", "T")
        (r / "app.py").write_text("x = 1\n")
        git(r, "add", "app.py")
        git(r, "commit", "-m", "init")

    base = git(repo, "rev-parse", "HEAD")
    wt = tmp_path / "wt"
    git(repo, "worktree", "add", "-b", "caseback/dev1", str(wt), "HEAD")

    lead = teams.LeadRecord(
        server="", pane="%1", tty="/dev/ttys001", root_pid=199, started_at=NOW,
        session_key=LEAD_KEY, agent="claude",
    )  # fmt: skip
    team = teams.create_team(
        project_cwd=str(repo), strategy="balanced", lead=lead, team_id=TEAM_HEX, now=NOW
    )
    m, _ = teams.reserve_slot(
        team.team_id, role="code", agent="codex", max_agents=4, snap=Snapshot(NOW), tmux=None,
        now=NOW,
    )  # fmt: skip
    assert m is not None

    # 1. A checkout belonging to a DIFFERENT git repository is refused.
    teams.activate_member(
        team.team_id, m.member_id, pane="%5", tty="/dev/ttys005", root_pid=555, started_at=NOW,
        prompt_marker="[caseback team developer-1 111111]", worktree_path=str(other),
        branch="caseback/dev1", base_commit=base,
    )  # fmt: skip
    reloaded = teams.load_team(team.team_id)
    assert reloaded is not None
    agents = [
        StubAgent("claude", "Claude Code"),
        StubAgent("codex", "Codex CLI"),
        StubAgent("antigravity", "Antigravity CLI"),
    ]
    cfg = config.RoutingConfig(teams=config.TeamsConfig(enabled=True, cross_provider=True))
    empty_tmux = Tmux(run=lambda args: "")
    bad_plan = teams.plan_review(
        reloaded, "developer-1", agents, Snapshot(NOW), cfg=cfg, tmux=empty_tmux, now=NOW, which=str
    )
    assert not bad_plan.ok
    assert bad_plan.error_code == "missing_checkout"
    assert "cannot be verified as belonging" in bad_plan.reason

    # 2. A symlinked worktree is also refused.
    link = tmp_path / "wt-link"
    link.symlink_to(wt)
    teams.activate_member(
        team.team_id, m.member_id, pane="%5", tty="/dev/ttys005", root_pid=555, started_at=NOW,
        prompt_marker="[caseback team developer-1 111111]", worktree_path=str(link),
        branch="caseback/dev1", base_commit=base,
    )  # fmt: skip
    reloaded = teams.load_team(team.team_id)
    assert reloaded is not None
    sym_plan = teams.plan_review(
        reloaded, "developer-1", agents, Snapshot(NOW), cfg=cfg, tmux=empty_tmux, now=NOW, which=str
    )
    assert not sym_plan.ok
    assert sym_plan.error_code == "missing_checkout"

    # 3. Valid worktree belonging to the repo enriches the review prompt with diff summary.
    teams.activate_member(
        team.team_id, m.member_id, pane="%5", tty="/dev/ttys005", root_pid=555, started_at=NOW,
        prompt_marker="[caseback team developer-1 111111]", worktree_path=str(wt),
        branch="caseback/dev1", base_commit=base,
    )  # fmt: skip
    reloaded = teams.load_team(team.team_id)
    assert reloaded is not None
    tmux = Tmux(
        run=lambda args: (
            "%9\t$1\t@9\t/dev/ttys009\t999" if args[:1] in (["new-window"], ["new-session"]) else ""
        )
    )
    fake_diff = gitdiff.Changes(files={"app.py": (12, 3)}, new=("tests/test_app.py",), at=NOW)
    res = teams.review(
        reloaded,
        "developer-1",
        agents,
        Snapshot(NOW),
        cfg=cfg,
        tmux=tmux,
        now=NOW,
        which=str,
        diff_reader=lambda f, b: fake_diff,
    )
    assert res.ok
    joined = " ".join(res.command)
    assert "caseback/dev1" in joined
    assert "app.py (+12/-3)" in joined
    assert "tests/test_app.py" in joined
    assert "never merge, commit, or remove worktrees" in joined


def test_learning_v1_to_v2_migration_and_delegation_accounting_privacy() -> None:
    # Seed a legacy v1 SQLite database without the `team` column.
    target = learning.path()
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    db = sqlite3.connect(target)
    db.executescript(
        """
        CREATE TABLE launches (at REAL, id TEXT PRIMARY KEY, project TEXT, role TEXT, agent TEXT,
            model TEXT, effort TEXT, kind TEXT);
        CREATE TABLE turns (at REAL, id TEXT, agent TEXT, model TEXT, effort TEXT, role TEXT,
            plan TEXT, window TEXT, cost REAL, PRIMARY KEY(id, window));
        CREATE TABLE activity (at REAL, session TEXT, agent TEXT, model TEXT, total INTEGER,
            delta INTEGER, PRIMARY KEY(session, total));
        CREATE TABLE resets (at REAL, agent TEXT, window TEXT, unused REAL,
            PRIMARY KEY(agent, window, at));
        CREATE TABLE maintenance (pruned_at REAL);
        INSERT INTO maintenance VALUES (NULL);
        PRAGMA user_version=1;
        """
    )
    db.commit()
    db.close()

    # Recording a launch triggers automatic v1 -> v2 migration and validates opaque team IDs.
    uid_ok = learning.Launch(
        "proj", "code", "codex", "gpt-6", "high", "auto", team=TEAM_HEX
    ).record()
    uid_bad = learning.Launch(
        "proj", "code", "codex", "gpt-6", "high", "auto", team="/secret/path or prompt"
    ).record()
    assert uid_ok
    assert uid_bad

    # Parallel team sessions record output tokens under opaque team ID even while concurrent.
    obs = learning.Observer()
    s1_a = _session("claude", "Claude Code", "lead-1", pid=101, status=Status.BUSY)
    s2_a = _session("codex", "Codex CLI", "dev-1", pid=102, status=Status.BUSY)
    s1_a = replace(s1_a, activity=Activity(model_id="opus", tokens=Tokens(output=1000)))
    s2_a = replace(s2_a, activity=Activity(model_id="gpt-6", tokens=Tokens(output=2000)))
    team_tags = {
        s1_a.key: TEAM_HEX,
        s2_a.key: TEAM_HEX,
        "antigravity:bad": "not-a-valid-team-id",
    }
    obs.observe(Snapshot(NOW, [s1_a, s2_a]), {}, team_tags)

    s1_b = replace(s1_a, activity=Activity(model_id="opus", tokens=Tokens(output=4000)))
    s2_b = replace(s2_a, activity=Activity(model_id="gpt-6", tokens=Tokens(output=8000)))
    s3_b = replace(
        _session("antigravity", "Antigravity", "bad", pid=103, status=Status.BUSY),
        started_at=NOW + 1,
        activity=Activity(model_id="gemini", tokens=Tokens(output=500)),
    )
    obs.observe(Snapshot(NOW + 10, [s1_b, s2_b, s3_b]), {}, team_tags)

    with learning.reader() as ro:
        assert ro.execute("PRAGMA user_version").fetchone()[0] == 2
        teams_stored = {
            row[0]
            for row in ro.execute("SELECT team FROM launches UNION SELECT team FROM activity")
        }
        assert teams_stored == {"", TEAM_HEX}

    rep = usage.report(NOW + 20, days=30)
    assert rep.team_count == 1
    assert rep.team_providers == [("codex", 1, 6000), ("claude", 1, 3000)]
    rendered = "\n".join(rep.lines())
    assert "Teams" in rendered
    assert "1 team" in rendered
    assert "codex" in rendered
    assert "(67%)" in rendered
    assert "claude" in rendered
    assert "(33%)" in rendered


# ── Phase 5: Ctrl-E Team mode, interactive approvals & grouped team cards ────


def test_ctrl_e_team_mode_toggle_preview_and_restrictions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("caseback.teams.shutil.which", str)
    agents = [
        StubAgent("claude", "Claude Code"),
        StubAgent("codex", "Codex CLI"),
        StubAgent("antigravity", "Antigravity CLI"),
    ]
    launcher = launch.Launcher(agents, str(tmp_path), str(tmp_path))
    snap = Snapshot(
        NOW,
        sessions=[_session(cwd=str(tmp_path))],
        limits=[lim("claude", "5h", 10.0), lim("codex", "5h", 25.0)],
    )
    tmux = Tmux(run=lambda args: "")

    # Disabled by default: Ctrl-E flashes notice and does not enable team_mode.
    view_off = LiveView(
        lambda now: snap,
        Painter(False),
        interval=2,
        bell=False,
        context_window=0,
        tmux=tmux,
        launcher=launcher,
        routing_config=config.RoutingConfig(),
    )
    view_off.refresh(NOW)
    frame = build(snap, Context(NOW, 100, str(tmp_path), Painter(False)))
    view_off.open_ask()
    assert view_off.ask_box is not None
    view_off.handle("\x05", frame, 20)
    assert not view_off.ask_box.team_mode
    assert "teams off" in view_off.flash

    # Enabled: Ctrl-E toggles team_mode in `a`, shows Available teammates, and launches a Lead.
    cfg = config.RoutingConfig(teams=config.TeamsConfig(enabled=True, max_agents=4))
    view = LiveView(
        lambda now: snap,
        Painter(False),
        interval=2,
        bell=False,
        context_window=0,
        tmux=tmux,
        launcher=launcher,
        routing_config=cfg,
    )
    view.refresh(NOW)
    view.open_ask()
    assert view.ask_box is not None
    # Pasted Ctrl-E must be ignored.
    view.handle_keys(["paste_start", "\x05", "paste_end"], frame, 20)
    assert not view.ask_box.team_mode

    # Deliberate Ctrl-E enables Team mode.
    view.handle("\x05", frame, 20)
    assert view.ask_box.team_mode
    preview = "\n".join(view.ask_lines(view.ask_box, 100, 30))
    assert "Team (up to 4)" in preview
    assert "Available teammates" in preview
    assert "Codex CLI" in preview
    assert "75% remaining" in preview

    # Submitting creates a Lead Choice carrying the team ID, role="lead", and Lead brief.
    view.ask_box.prompt = "Implement Stripe billing"
    view.handle("\n", frame, 20)
    assert view.start_with is not None
    assert view.start_with.team
    assert view.start_with.role == "lead"
    assert view.start_with.team_lead is not None
    assert "Caseback Team Lead" in " ".join(view.start_with.command)
    assert "Implement Stripe billing" in " ".join(view.start_with.command)

    # Ctrl-E must NOT toggle Team mode in H (handoff) or m (message).
    view.open_handoff(LEAD_KEY)
    assert view.ask_box is not None
    assert view.ask_box.parent == LEAD_KEY
    view.handle("\x05", frame, 20)
    assert not view.ask_box.team_mode


def test_interactive_approval_flow_approve_and_deny_without_premature_worktree(
    tmp_path: Path,
) -> None:
    lead = teams.LeadRecord(
        server="", pane="%1", tty="/dev/ttys001", root_pid=199, started_at=NOW,
        session_key=LEAD_KEY, agent="claude",
    )  # fmt: skip
    team = teams.create_team(
        project_cwd=str(tmp_path), strategy="balanced", lead=lead, team_id=TEAM_HEX, now=NOW
    )
    agents = [StubAgent("claude", "Claude Code"), StubAgent("codex", "Codex CLI")]
    cfg = config.RoutingConfig(
        teams=config.TeamsConfig(enabled=True, approve_writes=True, require_worktrees=True)
    )
    snap = Snapshot(NOW, sessions=[_session(cwd=str(tmp_path))])

    created_worktrees: list[str] = []

    class FakeWorktree(worktrees.Worktree):
        def create(self) -> None:
            created_worktrees.append(str(self.path))
            self.path.mkdir(parents=True, exist_ok=True)

    def plan_wt(folder: str) -> worktrees.Worktree:
        return FakeWorktree(
            source=tmp_path,
            path=tmp_path / "wt-1",
            cwd=tmp_path / "wt-1",
            branch="caseback/dev1",
            commit="1234567",
        )

    def tmux_run(args: list[str]) -> str | None:
        if args[:2] == ["list-panes", "-a"] and f"#{{{MARK}}}" in args[-1]:
            return "%0\t$1\t0\t0.15.0"
        if args[:1] == ["list-clients"]:
            return "/dev/ttys000\t$1"
        if args[:2] == ["display-message", "-p"] and "#{pane_pid}" in args[-1]:
            return "0\t199"
        if args[:1] in (["new-window"], ["new-session"]):
            return "%9\t$1\t@9\t/dev/ttys009\t999"
        return ""

    tmux = Tmux(run=tmux_run)
    holder: dict[str, teams.DelegateResult] = {}

    def run_delegate() -> None:
        holder["res"] = teams.delegate(
            team,
            agents,
            snap,
            "Implement webhooks",
            role="code",
            cfg=cfg,
            tmux=tmux,
            worktree=True,
            now=NOW,
            which=str,
            plan_worktree=plan_wt,
            approval_ui_ready=True,
            approval_timeout=5.0,
            approval_interval=0.05,
            is_alive=lambda pid: pid == 199,
        )

    worker = threading.Thread(target=run_delegate)
    worker.start()

    # Wait for the pending approval request to appear on disk.
    pending: list[teams.ApprovalRequest] = []
    for _ in range(100):
        pending = teams.pending_approvals()
        if pending:
            break
        threading.Event().wait(0.02)
    assert len(pending) == 1
    assert created_worktrees == []  # NEVER create a worktree before approval!

    # Dashboard opens approval overlay on 'A', ignores premature & pasted 'y', then approves.
    view = LiveView(
        lambda now: snap,
        Painter(False),
        interval=2,
        bell=False,
        context_window=0,
        tmux=tmux,
        close=lambda s: None,
        routing_config=cfg,
    )
    view.refresh(NOW)
    frame = build(snap, Context(NOW, 100, str(tmp_path), Painter(False)))
    assert "approval pending" in view.footer(100, 1, 20, frame.order)

    view.handle("A", frame, 20)
    assert view.approval is not None
    # Key before draw is ignored.
    view.handle("y", frame, 20)
    assert view.approval is not None
    # Draw the overlay so _approval_shown becomes True.
    overlay = "\n".join(view.approval_lines(view.approval, 100, 30))
    assert "Implement webhooks" in overlay
    assert "caseback/dev1" in overlay
    assert "write" in overlay
    # Pasted 'y' is still ignored.
    view.handle_keys(["paste_start", "y", "paste_end"], frame, 20)
    assert view.approval is not None
    # Deliberate 'y' approves it.
    view.handle("y", frame, 20)
    assert view.approval is None

    worker.join(timeout=5.0)
    assert not worker.is_alive()
    res = holder["res"]
    assert res.ok
    assert res.status == "launched"
    assert len(created_worktrees) == 1

    # Now test denial: slot is released and no worktree is created.
    created_worktrees.clear()
    holder.clear()
    worker2 = threading.Thread(target=run_delegate)
    worker2.start()
    pending = []
    for _ in range(100):
        pending = teams.pending_approvals()
        if pending:
            break
        threading.Event().wait(0.02)
    assert len(pending) == 1
    view.refresh(NOW)
    view.handle("A", frame, 20)
    assert view.approval is not None
    view.approval_lines(view.approval, 100, 30)
    view.handle("n", frame, 20)
    worker2.join(timeout=5.0)
    assert not worker2.is_alive()
    assert not holder["res"].ok
    assert holder["res"].error_code == "approval_denied"
    assert created_worktrees == []


def test_grouped_team_cards_and_orphan_indicators() -> None:
    lead = replace(
        _session("claude", "Claude Code", "lead-1", pid=100, status=Status.IDLE),
        activity=Activity(model_id="opus", tokens=Tokens(output=12_000)),
    )
    dev = replace(
        _session("codex", "Codex CLI", "dev-1", pid=101, status=Status.BUSY),
        activity=Activity(
            model_id="gpt-6", git_branch="caseback/webhooks", tokens=Tokens(output=8_000)
        ),
    )
    exp = replace(
        _session("antigravity", "Antigravity CLI", "exp-1", pid=102, status=Status.IDLE),
        activity=Activity(model_id="gemini", tokens=Tokens(output=4_000)),
    )
    snap = Snapshot(NOW, sessions=[lead, dev, exp])
    ctx = Context(
        now=NOW,
        width=100,
        home="/Users/test",
        painter=Painter(False),
        links={dev.key: (lead.key, "code"), exp.key: (lead.key, "explore")},
        session_teams={lead.key: TEAM_HEX, dev.key: TEAM_HEX, exp.key: TEAM_HEX},
        team_groups={
            TEAM_HEX: TeamGroup(
                team_id=TEAM_HEX,
                label="caseback",
                lead_key=lead.key,
                pending_approvals=1,
            )
        },
    )
    frame = build(snap, ctx)
    text = "\n".join(frame.body)
    assert "▼ TEAM  caseback" in text
    assert "3 agents" in text
    assert "24k out" in text
    assert "1 approval pending (A)" in text
    assert "Lead idle · 1 active teammate" in text
    assert "├─ " in text
    assert "└─ " in text
    assert frame.order[0] == lead.key
    assert set(frame.order) == {lead.key, dev.key, exp.key}

    # Missing / exited Lead flags surviving teammates clearly and keeps them selectable.
    orphan_snap = Snapshot(NOW, sessions=[dev, exp])
    orphan_ctx = Context(
        now=NOW,
        width=100,
        home="/Users/test",
        painter=Painter(False),
        links={dev.key: (lead.key, "code"), exp.key: (lead.key, "explore")},
        session_teams={dev.key: TEAM_HEX, exp.key: TEAM_HEX},
        team_groups={TEAM_HEX: TeamGroup(team_id=TEAM_HEX, label="caseback", lead_key=lead.key)},
    )
    orphan_frame = build(orphan_snap, orphan_ctx)
    orphan_text = "\n".join(orphan_frame.body)
    assert "Lead exited · 2 surviving teammates" in orphan_text
    assert set(orphan_frame.order) == {dev.key, exp.key}


# ── Phase 6: Real throwaway tmux integration tests ───────────────────────────


def test_ctrl_e_delivers_0x05_through_real_tmux(real_tmux: Run, tmp_path: Path) -> None:
    """Confirm Ctrl-E arrives as 0x05 through a real tmux pane (unlike Ctrl-O on macOS)."""
    out = tmp_path / "byte.txt"
    script = tmp_path / "read_key.py"
    script.write_text(
        "import sys, termios, tty\n"
        "fd = sys.stdin.fileno()\n"
        "old = termios.tcgetattr(fd)\n"
        "try:\n"
        "    tty.setraw(fd)\n"
        "    b = sys.stdin.buffer.read(1)\n"
        f"    open({str(out)!r}, 'w').write(b.hex())\n"
        "finally:\n"
        "    termios.tcsetattr(fd, termios.TCSADRAIN, old)\n"
    )
    made = real_tmux(["new-session", "-d", "-P", "-F", "#{pane_id}", f"{sys.executable} {script}"])
    assert made is not None
    pane = made.strip()
    assert wait_for(lambda: pane_format(real_tmux, pane, "#{pane_dead}") == "0")
    threading.Event().wait(0.2)
    real_tmux(["send-keys", "-t", pane, "C-e"])
    assert wait_for(lambda: out.exists() and out.read_text() == "05")


def test_team_delegate_tags_and_blocks_teammate_in_real_tmux(
    real_tmux: Run, tmp_path: Path
) -> None:
    """End-to-end on a real throwaway tmux server: Lead delegates a hidden teammate pane,
    tmux carries @caseback-team/@caseback-parent/@caseback-role, and a teammate presenting
    the Lead's ID is rejected for both team delegation and direct `caseback ask`."""
    made = real_tmux(
        [
            "new-session",
            "-d",
            "-P",
            "-F",
            "#{pane_id}\t#{pane_tty}\t#{pane_pid}",
            "sleep 30",
        ]
    )
    assert made is not None
    lead_pane, lead_tty, lead_pid_str = made.strip().split("\t")
    lead_pid = int(lead_pid_str)
    tmux = Tmux(run=real_tmux, ttys=lambda pids: {lead_pid: lead_tty})
    tmux.tag_pane(lead_pane, role="lead", team=TEAM_HEX)

    lead = teams.LeadRecord(
        server=tmux.server_id(),
        pane=lead_pane,
        tty=lead_tty,
        root_pid=lead_pid,
        started_at=NOW,
        session_key=LEAD_KEY,
        agent="claude",
    )
    team = teams.create_team(
        project_cwd=str(tmp_path), strategy="balanced", lead=lead, team_id=TEAM_HEX, now=NOW
    )

    class SleepAgent(StubAgent):
        def start_command(
            self,
            cwd: str,
            model: str = "",
            name: str = "",
            *,
            read_only: bool = False,
            prompt: str = "",
            effort: str = "",
        ) -> list[str]:
            return ["sleep", "30"]

    agents = [
        SleepAgent("claude", "Claude Code"),
        SleepAgent("codex", "Codex CLI"),
    ]
    cfg = config.RoutingConfig(
        teams=config.TeamsConfig(enabled=True, max_agents=4, approve_read_only=False)
    )
    lead_session = _session("claude", "Claude Code", "lead-1", pid=lead_pid, cwd=str(tmp_path))
    snap = Snapshot(NOW, sessions=[lead_session])
    tmux.refresh(snap.sessions)

    res = teams.delegate(
        team,
        agents,
        snap,
        "Investigate billing",
        role="explore",
        cfg=cfg,
        tmux=tmux,
        now=NOW,
        which=str,  # The fixture launches sleep, so no provider CLI is needed.
    )
    assert res.ok, res
    assert res.status == "launched"
    assert res.member_id == "explorer-1"
    mate_pane = res.pane_id
    assert pane_format(real_tmux, mate_pane, f"#{{{TEAM_OPTION}}}") == TEAM_HEX
    assert pane_format(real_tmux, mate_pane, f"#{{{PARENT_OPTION}}}") == LEAD_KEY
    assert pane_format(real_tmux, mate_pane, f"#{{{ROLE_OPTION}}}") == "explore"

    mate_tty = pane_format(real_tmux, mate_pane, "#{pane_tty}")
    mate_pid = int(pane_format(real_tmux, mate_pane, "#{pane_pid}"))
    mate_session = _session("codex", "Codex CLI", "mate-1", pid=mate_pid, cwd=str(tmp_path))
    both_snap = Snapshot(NOW, sessions=[lead_session, mate_session])
    tmux_both = Tmux(
        run=real_tmux,
        ttys=lambda pids: {
            p: t for p, t in ((lead_pid, lead_tty), (mate_pid, mate_tty)) if p in pids
        },
    )
    tmux_both.refresh(both_snap.sessions)

    # Even if a teammate passes the Lead's session ID via env, process ancestry places it
    # in the teammate pane -> refused by verify_lead AND blocked from direct `caseback ask`.
    spoofed = teams.identify_caller(
        both_snap.sessions,
        my_pid=mate_pid,
        env_keys=(LEAD_KEY,),
        caller_cwd=str(tmp_path),
        ancestors_of=lambda pid: [mate_pid],
    )
    assert spoofed.session is not None
    assert spoofed.session.key == mate_session.key
    lead_check = teams.verify_lead(spoofed, both_snap, tmux_both, cfg)
    assert not lead_check.ok
    assert lead_check.error_code == "depth_exceeded"
    ask_block = teams.check_ask_caller(
        both_snap,
        tmux_both,
        my_pid=mate_pid,
        env_keys=(LEAD_KEY,),
        caller_cwd=str(tmp_path),
        ancestors_of=lambda pid: [mate_pid],
    )
    assert ask_block
    assert "cannot launch" in ask_block


# ── Review regression tests (all 11 blockers & findings) ─────────────────────


def test_regression_direct_ask_with_dash_a_identifies_other_provider_teammate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Blocker #1: `caseback ask -a claude` invoked from a Codex teammate must still
    inspect all providers for caller identification and refuse the bypass."""
    claude_agent = StubAgent("claude", "Claude Code")
    codex_agent = StubAgent("codex", "Codex CLI")
    mate = _session("codex", "Codex CLI", "mate-1", pid=500, cwd=str(tmp_path))

    def fake_watched(args: object, home: str) -> tuple[list[StubAgent], dict[str, str]]:
        wanted = getattr(args, "agent", None)
        if wanted == ["claude"]:
            return [claude_agent], {}
        return [claude_agent, codex_agent], {}

    def fake_gather(
        agents: list[StubAgent], now: float, problems: object = None, routing: object = None
    ) -> Snapshot:
        ids = {a.id for a in agents}
        sessions = [mate] if "codex" in ids else []
        return Snapshot(now, sessions=sessions)

    tmux = _fake_tmux(
        pane_lines=[_pane_line("%2", "/dev/ttys002", team=TEAM_HEX, parent=LEAD_KEY, role="code")],
        ttys={500: "/dev/ttys002"},
    )
    monkeypatch.setattr(cli, "watched_agents", fake_watched)
    monkeypatch.setattr(cli, "gather", fake_gather)
    monkeypatch.setattr("caseback.ask.gather", fake_gather)
    monkeypatch.setattr("caseback.ask.Tmux", lambda: tmux)
    monkeypatch.setattr("caseback.ask.ancestors", lambda pid: [pid, 500])
    monkeypatch.setattr("caseback.ask.shutil.which", str)

    code = cli.main(["ask", "-a", "claude", "--cwd", str(tmp_path), "--json", "Bypass team"])
    assert code == 1
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "failed"
    assert "cannot launch sessions directly" in out["reason"]


def test_regression_slot_cap_enforced_during_pending_approval_and_after_completion(
    tmp_path: Path,
) -> None:
    """Blocker #2:
    (a) `team_status` during a pending approval must NOT mark a reserved slot as failed.
    (b) A completed delegation (`done`) must keep occupying its slot while its session/pane lives.
    """
    lead = teams.LeadRecord(
        server="", pane="%1", tty="/dev/ttys001", root_pid=199, started_at=NOW,
        session_key=LEAD_KEY, agent="claude",
    )  # fmt: skip
    team = teams.create_team(
        project_cwd=str(tmp_path), strategy="balanced", lead=lead, team_id=TEAM_HEX, now=NOW
    )
    agents = [StubAgent("claude", "Claude Code"), StubAgent("codex", "Codex CLI")]
    cfg = config.RoutingConfig(teams=config.TeamsConfig(enabled=True, max_agents=2))
    tmux_empty = Tmux(run=lambda args: "")

    # (a) Reserve a slot awaiting approval (pane == "").
    reserved, err = teams.reserve_slot(
        team.team_id, role="code", agent="codex", max_agents=2, snap=Snapshot(NOW), tmux=tmux_empty,
        now=NOW,
    )  # fmt: skip
    assert err == ""
    assert reserved is not None

    reloaded = teams.load_team(team.team_id)
    assert reloaded is not None
    status = teams.team_status(reloaded, Snapshot(NOW), tmux_empty)
    assert status.members[0].state == "reserved"
    # Slot must STILL be reserved on disk (NOT flipped to failed!).
    after_status = teams.load_team(team.team_id)
    assert after_status is not None
    assert after_status.members[0].status == "reserved"
    assert teams.active_slots(after_status, Snapshot(NOW), tmux_empty, now=NOW) == 2

    # Second delegation must be rejected with capacity_reached!
    second = teams.delegate(
        after_status, agents, Snapshot(NOW), "Second task", role="explore", cfg=cfg,
        tmux=tmux_empty, now=NOW, which=str,
    )  # fmt: skip
    assert not second.ok
    assert second.error_code == "capacity_reached"

    # (b) Activate and complete the turn while the teammate session/pane remains alive.
    marker = "[caseback team developer-1 778899]"
    teams.activate_member(
        team.team_id, reserved.member_id, pane="%7", tty="/dev/ttys007", root_pid=777,
        started_at=NOW, prompt_marker=marker,
    )  # fmt: skip
    done_s = Session(
        "codex", "Codex CLI", "conv-77", 780, str(tmp_path), Status.IDLE, "idle", True,
        NOW + 1, NOW + 5,
        activity=Activity(
            model_id="gpt-6",
            last_prompt=f"{marker} Build webhooks",
            last_prompt_at=NOW + 2,
            last_response="Implemented webhooks.",
            last_response_at=NOW + 4,
        ),
    )  # fmt: skip
    pane_alive = True
    tmux_live = Tmux(
        run=lambda args: (
            ("0\t777" if pane_alive else "1\t777")
            if args[:2] == ["display-message", "-p"] and "#{pane_pid}" in args[-1]
            else ""
        ),
        ttys=lambda pids: {780: "/dev/ttys007"},
    )
    res = teams.member_result(
        team.team_id, reserved.member_id, load=lambda _: Snapshot(NOW + 6, [done_s]),
        tmux=tmux_live, is_descendant=lambda p, r: (p, r) == (780, 777),
        diff_reader=lambda f, b: None,
    )  # fmt: skip
    assert res.status == "done"
    assert res.response == "Implemented webhooks."

    # Still alive -> still occupies 2/2 slots!
    done_team = teams.load_team(team.team_id)
    assert done_team is not None
    assert (
        teams.active_slots(
            done_team,
            Snapshot(NOW + 7, [done_s]),
            tmux_live,
            now=NOW + 7,
            is_alive=lambda p: p == 777,
        )
        == 2
    )

    # Once session exits AND pane dies, slot is finally released back to 1.
    pane_alive = False
    assert (
        teams.active_slots(
            done_team, Snapshot(NOW + 8, []), tmux_live, now=NOW + 8, is_alive=lambda p: False
        )
        == 1
    )


def test_regression_cold_start_move_into_tmux_registers_team_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Blocker #3: Starting a Team when no tmux server exists yet (move_into_tmux path)
    must persist the TeamRecord before os.execvp replaces the dashboard process."""
    monkeypatch.setattr("caseback.ui.tmux.shutil.which", str)
    monkeypatch.setattr("caseback.ui.tmux.shutil.get_terminal_size", lambda: (120, 40))

    exec_called: list[list[str]] = []

    def fake_run(args: list[str]) -> str | None:
        if args[:1] == ["list-sessions"]:
            return ""  # cold start: no existing tmux server!
        if args[:1] == ["new-session"]:
            return "%0\t$1"
        if args[:1] == ["split-window"]:
            return "%1"
        if args[:2] == ["display-message", "-p"] and "#{socket_path}" in args[-1]:
            return "/tmp/tmux-test/default\t4242"
        if args[:2] == ["display-message", "-p"] and "#{pane_tty}" in args[-1]:
            return "/dev/ttys005\t5050\t0\t0\t0\t1"
        return ""

    spec = launch.TeamLaunchSpec(
        team_id=TEAM_HEX,
        project_cwd=str(tmp_path),
        strategy="balanced",
        agent="claude",
        model="opus",
        effort="high",
        read_only=False,
        cwd=str(tmp_path),
    )
    tmux = Tmux(run=fake_run)
    view = LiveView(
        Snapshot,
        Painter(False),
        interval=2,
        bell=False,
        context_window=0,
        tmux=tmux,
        move=lambda s: move_into_tmux(
            [], run=fake_run, exec_=lambda cmd, argv: exec_called.append(argv), beside=s
        ),
        routing_config=config.RoutingConfig(teams=config.TeamsConfig(enabled=True)),
    )
    view.start_with = launch.Choice(
        label="Claude Code",
        detail="lead",
        cwd=str(tmp_path),
        command=("claude", "hi"),
        agent="claude",
        role="lead",
        team=TEAM_HEX,
        team_lead=spec,
    )
    monkeypatch.setattr("caseback.ui.live.shell_line", lambda cmd: "claude hi")
    monkeypatch.setattr(view, "screen", lambda **kw: None)
    view.start(0, None)

    assert exec_called
    saved = teams.load_team(TEAM_HEX)
    assert saved is not None
    assert saved.lead.pane == "%1"
    assert saved.lead.tty == "/dev/ttys005"
    assert saved.lead.root_pid == 5050
    assert saved.lead.server == "/tmp/tmux-test/default:4242"


def test_regression_pid_based_session_key_not_permanently_bound(tmp_path: Path) -> None:
    """Blocker #4: A temporary PID-based key (`session_id == ''`) must never be permanently
    bound so the real conversation ID is matched and completed once the provider writes it."""
    lead = teams.LeadRecord(
        server="", pane="%1", tty="/dev/ttys001", root_pid=199, started_at=NOW,
        session_key=LEAD_KEY, agent="claude",
    )  # fmt: skip
    team = teams.create_team(
        project_cwd=str(tmp_path), strategy="balanced", lead=lead, team_id=TEAM_HEX, now=NOW
    )
    m, _ = teams.reserve_slot(
        team.team_id, role="explore", agent="codex", max_agents=4, snap=Snapshot(NOW), tmux=None,
        now=NOW,
    )  # fmt: skip
    assert m is not None
    marker = "[caseback team explorer-1 445566]"
    teams.activate_member(
        team.team_id, m.member_id, pane="%7", tty="/dev/ttys007", root_pid=777, started_at=NOW,
        prompt_marker=marker,
    )  # fmt: skip
    tmux = Tmux(
        run=lambda args: (
            "0\t777" if args[:2] == ["display-message", "-p"] and "#{pane_pid}" in args[-1] else ""
        ),
        ttys=lambda pids: {780: "/dev/ttys007"},
    )

    # First snapshot: Codex has no conversation ID yet (`session_id=""` -> key "codex:780").
    pid_only = Session(
        "codex", "Codex CLI", "", 780, str(tmp_path), Status.NEW, "new", True, NOW + 1, NOW + 1
    )
    r1 = teams.member_result(
        team.team_id, "explorer-1", load=lambda _: Snapshot(NOW + 2, [pid_only]), tmux=tmux,
        is_descendant=lambda p, r: (p, r) == (780, 777), diff_reader=lambda f, b: None,
    )  # fmt: skip
    assert r1.status == "starting"
    stored = teams.load_team(team.team_id)
    assert stored is not None
    assert stored.members[0].session_key == ""  # NOT permanently bound to "codex:780"!

    # Next snapshot: genuine conversation ID appears with completed reply.
    real_conv = Session(
        "codex", "Codex CLI", "019a-real-conv", 780, str(tmp_path), Status.IDLE, "idle", True,
        NOW + 1, NOW + 5,
        activity=Activity(
            model_id="gpt-6",
            last_prompt=f"{marker} Inspect billing",
            last_prompt_at=NOW + 2,
            last_response="Billing uses Stripe.",
            last_response_at=NOW + 4,
        ),
    )  # fmt: skip
    r2 = teams.member_result(
        team.team_id, "explorer-1", load=lambda _: Snapshot(NOW + 6, [real_conv]), tmux=tmux,
        is_descendant=lambda p, r: (p, r) == (780, 777), diff_reader=lambda f, b: None,
    )  # fmt: skip
    assert r2.ok
    assert r2.status == "done"
    assert r2.session_key == "codex:019a-real-conv"
    assert r2.response == "Billing uses Stripe."


def test_regression_approval_revalidates_fresh_usage_and_config_before_launch(
    tmp_path: Path,
) -> None:
    """Blocker #5: If a provider hits high usage or is disallowed by project config while
    waiting for approval, launch must fail closed after approval without creating a worktree."""
    lead = teams.LeadRecord(
        server="", pane="%1", tty="/dev/ttys001", root_pid=199, started_at=NOW,
        session_key=LEAD_KEY, agent="claude",
    )  # fmt: skip
    team = teams.create_team(
        project_cwd=str(tmp_path), strategy="balanced", lead=lead, team_id=TEAM_HEX, now=NOW
    )
    agents = [StubAgent("claude", "Claude Code"), StubAgent("codex", "Codex CLI")]
    cfg_initial = config.RoutingConfig(
        teams=config.TeamsConfig(enabled=True, approve_writes=True, require_worktrees=True)
    )
    snap_initial = Snapshot(
        NOW, sessions=[_session(cwd=str(tmp_path))], limits=[lim("codex", "5h", 20.0)]
    )

    created_worktrees: list[str] = []

    class TrackWorktree(worktrees.Worktree):
        def create(self) -> None:
            created_worktrees.append(str(self.path))

    def plan_wt(folder: str) -> worktrees.Worktree:
        return TrackWorktree(tmp_path, tmp_path / "wt", tmp_path / "wt", "caseback/x", "1234567")

    def tmux_run(args: list[str]) -> str | None:
        if args[:2] == ["list-panes", "-a"] and f"#{{{MARK}}}" in args[-1]:
            return "%0\t$1\t0\t0.15.0"
        if args[:1] == ["list-clients"]:
            return "/dev/ttys000\t$1"
        if args[:2] == ["display-message", "-p"] and "#{pane_pid}" in args[-1]:
            return "0\t199"
        if args[:1] in (["new-window"], ["new-session"]):
            return "%9\t$1\t@9\t/dev/ttys009\t999"
        return ""

    tmux = Tmux(run=tmux_run)
    holder: dict[str, teams.DelegateResult] = {}

    # Fresh snapshot during post-approval revalidation reports Codex spiked to 95% usage!
    def fresh_snap(at: float) -> Snapshot:
        return Snapshot(
            at,
            sessions=[_session(cwd=str(tmp_path))],
            limits=[
                UsageLimits(
                    "codex",
                    "Codex CLI",
                    at,
                    (LimitWindow("5h", 95.0, resets_at=at + 3600),),
                )
            ],
        )

    def run_delegate() -> None:
        holder["res"] = teams.delegate(
            team, agents, snap_initial, "Write handler", role="code", cfg=cfg_initial, tmux=tmux,
            worktree=True, now=NOW, which=str, plan_worktree=plan_wt, approval_ui_ready=True,
            approval_timeout=5.0, approval_interval=0.05, is_alive=lambda p: p == 199,
            load_snap=fresh_snap, load_cfg=lambda: cfg_initial,
        )  # fmt: skip

    worker = threading.Thread(target=run_delegate)
    worker.start()
    pending: list[teams.ApprovalRequest] = []
    for _ in range(100):
        pending = teams.pending_approvals()
        if pending:
            break
        threading.Event().wait(0.02)
    assert len(pending) == 1
    teams.decide_approval(
        pending[0].team_id, pending[0].request_id, decision="approved", consumer_id="dash-1"
    )
    worker.join(timeout=5.0)
    assert not worker.is_alive()
    assert not holder["res"].ok
    assert holder["res"].error_code == "approval_stale"
    assert created_worktrees == []  # NO worktree created!


def test_regression_lead_with_role_tag_binds_session_and_never_shows_exited(
    tmp_path: Path,
) -> None:
    """Medium #6: A Lead pane tagged with `@caseback-role=lead` (no parent) appears in
    `tmux.links` as `('', 'lead')`; `_sync_team_leads` and `view.build` must still bind
    and display it as the active Lead (not `Lead exited`)."""
    lead = teams.LeadRecord(
        server="", pane="%1", tty="/dev/ttys001", root_pid=199, started_at=NOW,
        session_key="", agent="claude",
    )  # fmt: skip
    teams.create_team(
        project_cwd=str(tmp_path), strategy="balanced", lead=lead, team_id=TEAM_HEX, now=NOW
    )
    lead_s = _session("claude", "Claude Code", "lead-1", pid=200, cwd=str(tmp_path))
    mate_s = _session("codex", "Codex CLI", "mate-1", pid=300, cwd=str(tmp_path))
    tmux = _fake_tmux(
        pane_lines=[
            _pane_line("%1", "/dev/ttys001", team=TEAM_HEX, parent="", role="lead"),
            _pane_line("%2", "/dev/ttys002", team=TEAM_HEX, parent=LEAD_KEY, role="explore"),
        ],
        ttys={200: "/dev/ttys001", 300: "/dev/ttys002"},
    )
    snap = Snapshot(NOW, sessions=[lead_s, mate_s])
    view = LiveView(
        lambda now: snap,
        Painter(False),
        interval=2,
        bell=False,
        context_window=0,
        tmux=tmux,
        close=lambda s: None,
        routing_config=config.RoutingConfig(teams=config.TeamsConfig(enabled=True)),
    )
    view.refresh(NOW)
    assert tmux.links[LEAD_KEY] == ("", "lead")
    loaded = teams.load_team(TEAM_HEX)
    assert loaded is not None
    assert loaded.lead.session_key == LEAD_KEY

    session_teams, team_groups = view._team_context()
    frame = build(
        snap,
        Context(
            NOW, 100, str(tmp_path), Painter(False),
            links=tmux.links, session_teams=session_teams, team_groups=team_groups,
        ),
    )  # fmt: skip
    rendered = "\n".join(frame.body)
    assert "Lead exited" not in rendered
    assert frame.order[0] == LEAD_KEY


def test_regression_checkout_ownership_fails_closed_when_origin_not_git(tmp_path: Path) -> None:
    """Medium #7: If `team.project_cwd` has no verifiable Git identity, reviewing a
    worktree path pointing to a foreign Git repo must fail closed."""
    plain = tmp_path / "not-a-repo"
    plain.mkdir()
    _, foreign_wt, base = _init_git_worktree(tmp_path)
    lead = teams.LeadRecord(
        server="", pane="%1", tty="/dev/ttys001", root_pid=199, started_at=NOW,
        session_key=LEAD_KEY, agent="claude",
    )  # fmt: skip
    team = teams.create_team(
        project_cwd=str(plain), strategy="balanced", lead=lead, team_id=TEAM_HEX, now=NOW
    )
    team.members.append(
        teams.MemberRecord(
            member_id="developer-1", role="code", agent="codex", status="running",
            worktree_path=str(foreign_wt), branch="caseback/dev1", base_commit=base,
        )
    )  # fmt: skip
    agents = [
        StubAgent("claude", "Claude Code"),
        StubAgent("codex", "Codex CLI"),
        StubAgent("antigravity", "Antigravity CLI"),
    ]
    plan = teams.plan_review(
        team, "developer-1", agents, Snapshot(NOW),
        cfg=config.RoutingConfig(teams=config.TeamsConfig(enabled=True)),
        tmux=Tmux(run=lambda args: ""), now=NOW, which=str,
    )  # fmt: skip
    assert not plan.ok
    assert plan.error_code == "missing_checkout"


def test_regression_ctrl_g_plus_ctrl_e_records_lead_worktree_for_delegation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Medium #8: Combining Ctrl-G and Ctrl-E starts the Lead in its worktree and delegates
    explorers to that worktree while still applying the original project's provider rules."""
    repo, wt, base = _init_git_worktree(tmp_path)
    monkeypatch.setattr("caseback.teams.shutil.which", str)
    monkeypatch.setattr(
        "caseback.ui.live.worktrees.plan",
        lambda folder: worktrees.Worktree(repo, wt, wt, "caseback/lead", base),
    )
    agents = [
        StubAgent("claude", "Claude Code"),
        StubAgent("codex", "Codex CLI"),
        StubAgent("antigravity", "Antigravity CLI"),
    ]
    cfg = config.RoutingConfig(
        projects={repo: config.Project(allow=("claude", "codex"))},
        teams=config.TeamsConfig(enabled=True, max_agents=4),
    )
    snap = Snapshot(NOW, limits=[lim("claude", "5h", 10.0), lim("codex", "5h", 20.0)])
    view = LiveView(
        lambda now: snap,
        Painter(False),
        interval=2,
        bell=False,
        context_window=0,
        tmux=Tmux(run=lambda args: ""),
        launcher=launch.Launcher(agents, str(tmp_path), str(repo)),
        routing_config=cfg,
    )
    view.refresh(NOW)
    frame = build(snap, Context(NOW, 100, str(tmp_path), Painter(False)))
    view.open_ask()
    assert view.ask_box is not None
    view.handle("\x07", frame, 20)  # Ctrl-G (worktree)
    view.handle("\x05", frame, 20)  # Ctrl-E (team)
    view.ask_box.prompt = "Refactor billing"
    view.handle("\n", frame, 20)
    assert view.start_with is not None
    spec = view.start_with.team_lead
    assert spec is not None
    assert spec.project_cwd == str(repo)
    assert spec.cwd == str(wt)

    # Register Lead and verify an explore delegation inspects `wt` while enforcing `repo` rules.
    view._register_team_lead(spec, "%1", Tmux(run=lambda args: ""))
    team = teams.load_team(spec.team_id)
    assert team is not None
    assert team.project_cwd == str(repo)
    assert team.lead.cwd == str(wt)
    plan = teams.plan_delegation(
        team, agents, snap, "Inspect billing", role="explore", cfg=cfg,
        tmux=Tmux(run=lambda args: ""), now=NOW, which=str,
    )  # fmt: skip
    assert plan.ok
    assert plan.cwd == str(wt)
    assert plan.candidate is not None
    assert plan.candidate.agent == "codex"  # antigravity excluded by repo's allow list!


def test_regression_small_terminal_approval_shows_prompt_or_blocks_blind_y(
    tmp_path: Path,
) -> None:
    """Medium #9: Small terminals (e.g. 8 rows) compact the header so the prompt is visible;
    ultra-tiny terminals (<4 rows) where zero prompt lines fit must refuse `y`."""
    lead = teams.LeadRecord(
        server="", pane="%1", tty="/dev/ttys001", root_pid=199, started_at=NOW,
        session_key=LEAD_KEY, agent="claude",
    )  # fmt: skip
    teams.create_team(
        project_cwd=str(tmp_path), strategy="balanced", lead=lead, team_id=TEAM_HEX, now=NOW
    )
    req = teams.create_approval(
        team_id=TEAM_HEX, member_id="developer-1", role="code", agent="codex",
        agent_name="Codex CLI", model="gpt-6", effort="high", read_only=False, cwd=str(tmp_path),
        worktree_path=str(tmp_path / "wt"), branch="caseback/dev1",
        prompt="DELETE production tables?", reason="selected",
    )  # fmt: skip
    cfg = config.RoutingConfig(teams=config.TeamsConfig(enabled=True))
    snap = Snapshot(NOW)
    view = LiveView(
        lambda now: snap, Painter(False), interval=2, bell=False, context_window=0,
        close=lambda s: None, routing_config=cfg,
    )  # fmt: skip
    view.refresh(NOW)
    frame = build(snap, Context(NOW, 80, str(tmp_path), Painter(False)))
    view.handle("A", frame, 8)
    assert view.approval is not None

    # 8 rows: compact header leaves room to show the prompt visibly.
    lines_8 = "\n".join(view.approval_lines(view.approval, 80, 8))
    assert "DELETE production tables?" in lines_8
    assert view._approval_prompt_visible is True

    # 3 rows: zero prompt lines fit -> must refuse `y` so user cannot blindly approve!
    lines_3 = "\n".join(view.approval_lines(view.approval, 80, 3))
    assert "Terminal too small" in lines_3
    assert view._approval_prompt_visible is False
    view.handle("y", frame, 3)
    assert view.approval is not None  # STILL pending!
    assert "resize taller" in view.flash
    still_pending = teams.load_approval(TEAM_HEX, req.request_id)
    assert still_pending is not None
    assert still_pending.status == "pending"

    # Denying with `n` is still allowed even on tiny terminals.
    view.handle("n", frame, 3)
    assert view.approval is None
    denied = teams.load_approval(TEAM_HEX, req.request_id)
    assert denied is not None
    assert denied.status == "denied"


def test_regression_inactive_historical_codex_team_does_not_block_ask(tmp_path: Path) -> None:
    """Medium #10: Dead/historical Codex team records must not block unrelated unverified
    Codex `caseback ask` calls."""
    dead_lead = teams.LeadRecord(
        server="", pane="%99", tty="/dev/ttys099", root_pid=99999, started_at=NOW - 3600,
        session_key="codex:old-lead", agent="codex",
    )  # fmt: skip
    team = teams.create_team(
        project_cwd=str(tmp_path), strategy="balanced", lead=dead_lead, team_id=TEAM_HEX,
        now=NOW - 3600,
    )  # fmt: skip
    team.members.append(
        teams.MemberRecord(
            member_id="developer-1", role="code", agent="codex", status="done",
            pane="%98", root_pid=99998, session_key="codex:old-dev",
        )
    )  # fmt: skip
    teams._write_private_json(teams.state_path(TEAM_HEX), team.to_dict())

    unrelated = _session("codex", "Codex CLI", "solo-1", pid=500, cwd=str(tmp_path))
    snap = Snapshot(NOW, sessions=[unrelated])
    tmux = Tmux(run=lambda args: "")
    blocked = teams.check_ask_caller(
        snap,
        tmux,
        my_pid=501,
        env_keys=("codex:solo-1",),
        caller_cwd=str(tmp_path),
        ancestors_of=lambda pid: [501, 400],
        args_of=lambda pids: {400: ["codex", "app-server"]},
        known_sessions={"codex:solo-1": "guessed"},
        now=NOW,
        is_alive=lambda pid: pid == 500,
    )
    assert blocked == ""


def test_regression_install_skill_supports_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Low #11: `caseback team install-skill --json` returns versioned JSON."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))

    assert cli.main(["team", "install-skill", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["schema_version"] == teams.SCHEMA_VERSION
    assert payload["ok"] is True
    assert len(payload["paths"]) == 2

    # Conflict returns versioned JSON error.
    Path(payload["paths"][0]).write_text("modified")
    assert cli.main(["team", "install-skill", "--json"]) == 1
    err = json.loads(capsys.readouterr().out)
    assert err["schema_version"] == teams.SCHEMA_VERSION
    assert err["ok"] is False
    assert err["error"] == "install_failed"


def test_regression_failed_or_superseded_teammate_still_occupies_slot_while_alive(
    tmp_path: Path,
) -> None:
    """A failed or superseded delegation must keep occupying its slot while the teammate's
    session/pane is still running; a 3rd reservation with max_agents = 2 must be refused."""
    lead = teams.LeadRecord(
        server="", pane="%1", tty="/dev/ttys001", root_pid=199, started_at=NOW,
        session_key=LEAD_KEY, agent="claude",
    )  # fmt: skip
    team = teams.create_team(
        project_cwd=str(tmp_path), strategy="balanced", lead=lead, team_id=TEAM_HEX, now=NOW
    )
    m, err = teams.reserve_slot(
        team.team_id, role="explore", agent="codex", max_agents=2, snap=Snapshot(NOW), tmux=None,
        now=NOW,
    )  # fmt: skip
    assert err == ""
    assert m is not None
    teams.activate_member(
        team.team_id, m.member_id, pane="%7", tty="/dev/ttys007", root_pid=777, started_at=NOW,
        prompt_marker="[caseback team explorer-1 dead01]",
    )  # fmt: skip

    # Supersede the turn so `member.status` transitions to "failed", while session stays alive.
    superseded_s = Session(
        "codex", "Codex CLI", "conv-sup", 780, str(tmp_path), Status.IDLE, "idle", True,
        NOW + 1, NOW + 5,
        activity=Activity(
            model_id="gpt-6",
            last_prompt="Manual prompt that superseded the delegation",
            last_prompt_at=NOW + 2,
            last_response="Manual reply",
            last_response_at=NOW + 4,
        ),
    )  # fmt: skip
    tmux_live = Tmux(
        run=lambda args: (
            "0\t777" if args[:2] == ["display-message", "-p"] and "#{pane_pid}" in args[-1] else ""
        ),
        ttys=lambda pids: {780: "/dev/ttys007"},
    )
    res = teams.member_result(
        team.team_id, m.member_id, load=lambda _: Snapshot(NOW + 6, [superseded_s]), tmux=tmux_live,
        is_descendant=lambda p, r: (p, r) == (780, 777), diff_reader=lambda f, b: None,
    )  # fmt: skip
    assert res.status == "failed"

    # Still running -> still occupies 2/2 slots and blocks a 3rd reservation!
    reloaded = teams.load_team(team.team_id)
    assert reloaded is not None
    assert teams.active_slots(
        reloaded, Snapshot(NOW + 7, [superseded_s]), tmux_live, now=NOW + 7,
        is_alive=lambda p: p == 777,
    ) == 2  # fmt: skip
    extra, extra_err = teams.reserve_slot(
        team.team_id, role="explore", agent="codex", max_agents=2,
        snap=Snapshot(NOW + 7, [superseded_s]), tmux=tmux_live, now=NOW + 7,
        is_alive=lambda p: p == 777,
    )  # fmt: skip
    assert extra is None
    assert "cap" in extra_err


def test_regression_require_worktrees_enabled_during_approval_blocks_shared_checkout_launch(
    tmp_path: Path,
) -> None:
    """If `require_worktrees` is turned on while a shared-checkout write delegation awaits
    approval, post-approval revalidation must fail closed without launching."""
    lead = teams.LeadRecord(
        server="", pane="%1", tty="/dev/ttys001", root_pid=199, started_at=NOW,
        session_key=LEAD_KEY, agent="claude",
    )  # fmt: skip
    team = teams.create_team(
        project_cwd=str(tmp_path), strategy="balanced", lead=lead, team_id=TEAM_HEX, now=NOW
    )
    agents = [StubAgent("claude", "Claude Code"), StubAgent("codex", "Codex CLI")]
    cfg_before = config.RoutingConfig(
        teams=config.TeamsConfig(enabled=True, approve_writes=True, require_worktrees=False)
    )
    cfg_after = config.RoutingConfig(
        teams=config.TeamsConfig(enabled=True, approve_writes=True, require_worktrees=True)
    )
    snap = Snapshot(NOW, sessions=[_session(cwd=str(tmp_path))])
    launched_panes: list[list[str]] = []

    def tmux_run(args: list[str]) -> str | None:
        if args[:2] == ["list-panes", "-a"] and f"#{{{MARK}}}" in args[-1]:
            return "%0\t$1\t0\t0.15.0"
        if args[:1] == ["list-clients"]:
            return "/dev/ttys000\t$1"
        if args[:2] == ["display-message", "-p"] and "#{pane_pid}" in args[-1]:
            return "0\t199"
        if args[:1] in (["new-window"], ["new-session"]):
            launched_panes.append(args)
            return "%9\t$1\t@9\t/dev/ttys009\t999"
        return ""

    tmux = Tmux(run=tmux_run)
    holder: dict[str, teams.DelegateResult] = {}

    def run_delegate() -> None:
        holder["res"] = teams.delegate(
            team, agents, snap, "Edit billing", role="code", cfg=cfg_before, tmux=tmux,
            worktree=False, now=NOW, which=str, approval_ui_ready=True, approval_timeout=5.0,
            approval_interval=0.05, is_alive=lambda p: p == 199, load_cfg=lambda: cfg_after,
        )  # fmt: skip

    worker = threading.Thread(target=run_delegate)
    worker.start()
    pending: list[teams.ApprovalRequest] = []
    for _ in range(100):
        pending = teams.pending_approvals()
        if pending:
            break
        threading.Event().wait(0.02)
    assert len(pending) == 1
    teams.decide_approval(
        pending[0].team_id, pending[0].request_id, decision="approved", consumer_id="dash-1"
    )
    worker.join(timeout=5.0)
    assert not worker.is_alive()
    assert not holder["res"].ok
    assert holder["res"].error_code == "approval_stale"
    assert "worktrees are now required" in holder["res"].reason
    assert launched_panes == []


def test_regression_verify_lead_does_not_bind_temporary_pid_session_key(tmp_path: Path) -> None:
    """`verify_lead` must not permanently bind a temporary PID-based session key before
    Codex supplies its real conversation ID, avoiding a subsequent `session_mismatch`."""
    lead = teams.LeadRecord(
        server="", pane="%1", tty="/dev/ttys001", root_pid=199, started_at=NOW,
        session_key="", agent="codex",
    )  # fmt: skip
    teams.create_team(
        project_cwd=str(tmp_path), strategy="balanced", lead=lead, team_id=TEAM_HEX, now=NOW
    )
    cfg = config.RoutingConfig(teams=config.TeamsConfig(enabled=True))
    tmux = _fake_tmux(
        pane_lines=[_pane_line("%1", "/dev/ttys001", team=TEAM_HEX, parent="", role="lead")],
        ttys={200: "/dev/ttys001"},
        pane_states={"%1": PaneState("/dev/ttys001", 199, False, False, False, True)},
    )
    # 1. Temporary PID key (`session_id=""` -> key "codex:200").
    pid_lead = Session(
        "codex", "Codex CLI", "", 200, str(tmp_path), Status.BUSY, "busy", True, NOW, NOW
    )
    snap1 = Snapshot(NOW, sessions=[pid_lead])
    tmux.refresh(snap1.sessions)
    v1 = teams.verify_lead(
        teams.CallerIdentity("pid", session=pid_lead, verified=True),
        snap1,
        tmux,
        cfg,
        is_descendant=lambda p, r: (p, r) == (200, 199),
        proc_start=lambda p: NOW,
    )
    assert v1.ok
    saved1 = teams.load_team(TEAM_HEX)
    assert saved1 is not None
    assert saved1.lead.session_key == ""  # NOT bound to temporary "codex:200"!

    # A verified pane alone cannot supply a stable parent tag for a child.
    agents = [StubAgent("codex", "Codex CLI"), StubAgent("claude", "Claude Code")]
    early = teams.delegate(
        saved1,
        agents,
        snap1,
        "Inspect the project",
        role="explore",
        cfg=cfg,
        tmux=tmux,
        now=NOW,
        which=str,
    )
    assert not early.ok
    assert early.error_code == "lead_not_ready"
    saved1 = teams.load_team(TEAM_HEX)
    assert saved1 is not None
    assert not saved1.members

    # 2. Permanent conversation ID arrives -> verifies AND binds cleanly without session_mismatch.
    real_lead = Session(
        "codex", "Codex CLI", "019a-lead", 200, str(tmp_path), Status.BUSY, "busy", True, NOW, NOW
    )
    snap2 = Snapshot(NOW + 2, sessions=[real_lead])
    tmux.refresh(snap2.sessions)
    v2 = teams.verify_lead(
        teams.CallerIdentity("pid", session=real_lead, verified=True),
        snap2,
        tmux,
        cfg,
        is_descendant=lambda p, r: (p, r) == (200, 199),
        proc_start=lambda p: NOW,
    )
    assert v2.ok
    saved2 = teams.load_team(TEAM_HEX)
    assert saved2 is not None
    assert saved2.lead.session_key == "codex:019a-lead"


def test_dashboard_ignores_parentless_teammate_before_lead_id_arrives(tmp_path: Path) -> None:
    lead = teams.LeadRecord("", "%1", "/dev/ttys001", 199, NOW, "", "codex")
    teams.create_team(
        project_cwd=str(tmp_path), strategy="balanced", lead=lead, team_id=TEAM_HEX, now=NOW
    )
    # Even a pane with the same provider and role cannot claim the recorded Lead's identity.
    mate = _session("codex", "Codex CLI", "mate", pid=300)
    pending = _session("codex", "Codex CLI", "", pid=200)
    tmux = _fake_tmux(
        pane_lines=[
            _pane_line("%2", "/dev/ttys002", team=TEAM_HEX, role="lead"),
            _pane_line("%1", "/dev/ttys001", team=TEAM_HEX, role="lead"),
        ],
        ttys={200: "/dev/ttys001", 300: "/dev/ttys002"},
    )
    view = LiveView(
        lambda at: Snapshot(at, sessions=[mate, pending]),
        Painter(False),
        interval=2,
        bell=False,
        context_window=0,
        tmux=tmux,
        close=lambda _: None,
    )
    view.refresh(NOW)
    saved = teams.load_team(TEAM_HEX)
    assert saved is not None
    assert not saved.lead.session_key
    pending.session_id = "real-lead"
    view.refresh(NOW + 2)
    saved = teams.load_team(TEAM_HEX)
    assert saved is not None
    assert saved.lead.session_key == "codex:real-lead"


def test_regression_member_result_wait_reloads_external_cancellation(tmp_path: Path) -> None:
    """`member_result(..., wait=True)` must reload the member record on each poll so a
    cancellation persisted by another process exits immediately instead of timing out."""
    lead = teams.LeadRecord(
        server="", pane="%1", tty="/dev/ttys001", root_pid=199, started_at=NOW,
        session_key=LEAD_KEY, agent="claude",
    )  # fmt: skip
    team = teams.create_team(
        project_cwd=str(tmp_path), strategy="balanced", lead=lead, team_id=TEAM_HEX, now=NOW
    )
    m, _ = teams.reserve_slot(
        team.team_id, role="code", agent="codex", max_agents=4, snap=Snapshot(NOW), tmux=None,
        now=NOW,
    )  # fmt: skip
    assert m is not None
    tmux = Tmux(run=lambda args: "")
    polls = 0

    def loader(at: float) -> Snapshot:
        nonlocal polls
        polls += 1
        if polls == 2:
            # Another process cancels the reserved member on disk!
            teams.release_slot(team.team_id, m.member_id, status="cancelled")
        return Snapshot(at, sessions=[])

    res = teams.member_result(
        team.team_id, m.member_id, load=loader, tmux=tmux, wait=True, timeout=5.0, interval=0.2,
        diff_reader=lambda f, b: None,
    )  # fmt: skip
    assert not res.ok
    assert res.status == "cancelled"
    assert res.exit_code == 1  # NOT 124 (timed_out)!


def test_regression_shared_lead_worktree_diff_reads_lead_cwd(tmp_path: Path) -> None:
    """When a teammate shares the Lead's worktree (`team.lead.cwd`), both `member_result`
    and `review` must read diffs from `team.lead.cwd`, not `team.project_cwd`."""
    repo, wt, base = _init_git_worktree(tmp_path, branch="caseback/lead")
    lead = teams.LeadRecord(
        server="", pane="%1", tty="/dev/ttys001", root_pid=199, started_at=NOW,
        session_key=LEAD_KEY, agent="claude", cwd=str(wt),
    )  # fmt: skip
    team = teams.create_team(
        project_cwd=str(repo), strategy="balanced", lead=lead, team_id=TEAM_HEX, now=NOW
    )
    m, _ = teams.reserve_slot(
        team.team_id, role="code", agent="codex", max_agents=4, snap=Snapshot(NOW), tmux=None,
        now=NOW,
    )  # fmt: skip
    assert m is not None
    teams.activate_member(
        team.team_id, m.member_id, pane="%5", tty="/dev/ttys005", root_pid=555, started_at=NOW,
        prompt_marker="[caseback team developer-1 112233]", worktree_path="", branch="",
        base_commit=base,
    )  # fmt: skip

    seen_result_cwds: list[str] = []
    tmux = Tmux(
        run=lambda args: (
            "0\t555"
            if args[:2] == ["display-message", "-p"] and "#{pane_pid}" in args[-1]
            else (
                "%9\t$1\t@9\t/dev/ttys009\t999"
                if args[:1] in (["new-window"], ["new-session"])
                else ""
            )
        )
    )
    fake_diff = gitdiff.Changes(files={"wt_only.py": (7, 0)}, new=(), at=NOW)

    def read_result_diff(folder: str, base_ref: str) -> gitdiff.Changes | None:
        seen_result_cwds.append(folder)
        return fake_diff

    res = teams.member_result(
        team.team_id, m.member_id, load=lambda _: Snapshot(NOW), tmux=tmux,
        diff_reader=read_result_diff,
    )  # fmt: skip
    assert seen_result_cwds == [str(wt)]
    assert res.diff == fake_diff

    seen_review_cwds: list[str] = []

    def read_review_diff(folder: str, base_ref: str) -> gitdiff.Changes | None:
        seen_review_cwds.append(folder)
        return fake_diff

    reloaded = teams.load_team(team.team_id)
    assert reloaded is not None
    agents = [
        StubAgent("claude", "Claude Code"),
        StubAgent("codex", "Codex CLI"),
        StubAgent("antigravity", "Antigravity CLI"),
    ]
    rev = teams.review(
        reloaded, m.member_id, agents, Snapshot(NOW),
        cfg=config.RoutingConfig(teams=config.TeamsConfig(enabled=True, cross_provider=True)),
        tmux=tmux, now=NOW, which=str, diff_reader=read_review_diff,
    )  # fmt: skip
    assert rev.ok
    assert seen_review_cwds == [str(wt)]
    assert "wt_only.py (+7/-0)" in " ".join(rev.command)


def test_claude_teammate_watching_with_final_response_and_turn_end_completes_result(
    tmp_path: Path,
) -> None:
    lead = teams.LeadRecord(
        server="", pane="%1", tty="/dev/ttys001", root_pid=199, started_at=NOW,
        session_key="codex:lead-1", agent="codex",
    )  # fmt: skip
    team = teams.create_team(
        project_cwd=str(tmp_path), strategy="balanced", lead=lead, team_id=TEAM_HEX, now=NOW
    )
    m, _ = teams.reserve_slot(
        team.team_id, role="explore", agent="claude", max_agents=4, snap=Snapshot(NOW), tmux=None,
        now=NOW,
    )  # fmt: skip
    assert m is not None
    marker = "[caseback team explorer-1 998877]"
    teams.activate_member(
        team.team_id, m.member_id, pane="%7", tty="/dev/ttys007", root_pid=777, started_at=NOW,
        prompt_marker=marker,
    )  # fmt: skip
    tmux = Tmux(
        run=lambda args: (
            "0\t777" if args[:2] == ["display-message", "-p"] and "#{pane_pid}" in args[-1] else ""
        ),
        ttys=lambda pids: {780: "/dev/ttys007"},
    )

    interim = Session(
        "claude", "Claude Code", "c-watch", 780, str(tmp_path), Status.WATCHING, "watching", True,
        NOW + 1, NOW + 3,
        activity=Activity(
            model_id="opus",
            last_prompt=f"{marker} Inspect logs",
            last_prompt_at=NOW + 2,
            last_response="Still checking...",
            response_final=False,
            last_response_at=NOW + 3,
            last_turn_end=NOW + 4,
        ),
    )  # fmt: skip
    r1 = teams.member_result(
        team.team_id, m.member_id, load=lambda _: Snapshot(NOW + 4, [interim]), tmux=tmux,
        is_descendant=lambda p, r: (p, r) == (780, 777), diff_reader=lambda f, b: None,
    )  # fmt: skip
    assert r1.status == "busy"
    assert r1.response == ""

    done_watching = replace(
        interim,
        activity=Activity(
            model_id="opus",
            last_prompt=f"{marker} Inspect logs",
            last_prompt_at=NOW + 2,
            last_response="Found root cause in worker.py.",
            response_final=True,
            last_response_at=NOW + 5,
            last_turn_end=NOW + 6,
        ),
    )
    r2 = teams.member_result(
        team.team_id, m.member_id, load=lambda _: Snapshot(NOW + 7, [done_watching]), tmux=tmux,
        is_descendant=lambda p, r: (p, r) == (780, 777), diff_reader=lambda f, b: None,
    )  # fmt: skip
    assert r2.ok
    assert r2.status == "done"
    assert r2.response == "Found root cause in worker.py."


def test_read_only_claude_teammate_blocks_exit_plan_mode_and_clears_done_plan_wait(
    tmp_path: Path,
) -> None:
    lead = teams.LeadRecord(
        server="", pane="%1", tty="/dev/ttys001", root_pid=199, started_at=NOW,
        session_key="codex:lead-1", agent="codex",
    )  # fmt: skip
    team = teams.create_team(
        project_cwd=str(tmp_path), strategy="balanced", lead=lead, team_id=TEAM_HEX, now=NOW
    )
    agents = [StubAgent("claude", "Claude Code"), StubAgent("codex", "Codex CLI")]
    cfg = config.RoutingConfig(teams=config.TeamsConfig(enabled=True, max_agents=4))
    tmux = _fake_tmux(pane_lines=[], ttys={})

    ro = teams.delegate(
        team,
        agents,
        Snapshot(NOW),
        "Review server.py",
        role="review",
        cfg=cfg,
        tmux=tmux,
        dry_run=True,
        now=NOW,
        which=str,
    )
    assert ro.ok
    assert ro.agent == "claude"
    assert "--disallowedTools=ExitPlanMode" in ro.command
    assert ro.command.index("--disallowedTools=ExitPlanMode") < ro.command.index("--")

    # A teammate already marked done whose pane is sitting on WaitReason.PLAN does not need input.
    m, _ = teams.reserve_slot(
        team.team_id, role="review", agent="claude", read_only=True, max_agents=4,
        snap=Snapshot(NOW), tmux=None, now=NOW,
    )  # fmt: skip
    assert m is not None
    teams.activate_member(
        team.team_id, m.member_id, pane="%8", tty="/dev/ttys008", root_pid=888, started_at=NOW,
        prompt_marker="[caseback team reviewer-1 aaa111]",
    )  # fmt: skip
    plan_session = Session(
        "claude", "Claude Code", "c-plan", 890, str(tmp_path), Status.WAITING, "waiting", True,
        NOW + 1, NOW + 2, waiting_for=WaitReason.PLAN,
        activity=Activity(
            last_prompt="[caseback team reviewer-1 aaa111] Review server.py",
            last_prompt_at=NOW + 1,
            last_response="Looks clean.",
            last_response_at=NOW + 2,
            waiting_on="Review plan",
        ),
    )  # fmt: skip
    pane_tmux = Tmux(
        run=lambda args: (
            "0\t888" if args[:2] == ["display-message", "-p"] and "#{pane_pid}" in args[-1] else ""
        ),
        ttys=lambda pids: {890: "/dev/ttys008"},
    )
    snap = Snapshot(NOW + 3, [plan_session])
    st1 = teams.team_status(
        teams.load_team(team.team_id) or team,
        snap,
        pane_tmux,
        cfg=cfg,
        is_descendant=lambda p, r: (p, r) == (890, 888),
    )
    assert st1.members[0].state == "done"
    assert st1.members[0].needs_input is False
    # Re-polling after persisted done still suppresses plan wait.
    st2 = teams.team_status(
        teams.load_team(team.team_id) or team,
        snap,
        pane_tmux,
        cfg=cfg,
        is_descendant=lambda p, r: (p, r) == (890, 888),
    )
    assert st2.members[0].needs_input is False
    assert st2.members[0].waiting_for == ""


def test_dry_run_checks_capacity_and_lead_readiness_and_retire_frees_slot(
    tmp_path: Path,
) -> None:
    # Unbound lead fails dry_run with lead_not_ready.
    unbound_lead = teams.LeadRecord(
        server="", pane="%1", tty="/dev/ttys001", root_pid=199, started_at=NOW,
        session_key="", agent="codex",
    )  # fmt: skip
    unbound_team = teams.create_team(
        project_cwd=str(tmp_path), strategy="balanced", lead=unbound_lead, now=NOW
    )
    agents = [StubAgent("claude", "Claude Code"), StubAgent("codex", "Codex CLI")]
    cfg = config.RoutingConfig(teams=config.TeamsConfig(enabled=True, max_agents=2))
    not_ready = teams.delegate(
        unbound_team, agents, Snapshot(NOW), "Check tests", role="explore", cfg=cfg,
        tmux=_fake_tmux(pane_lines=[], ttys={}), dry_run=True, now=NOW, which=str,
    )  # fmt: skip
    assert not not_ready.ok
    assert not_ready.error_code == "lead_not_ready"

    # Full team (2/2) fails dry_run with capacity_reached and suggests retiring finished member.
    lead = teams.LeadRecord(
        server="", pane="%1", tty="/dev/ttys001", root_pid=199, started_at=NOW,
        session_key="codex:lead-1", agent="codex",
    )  # fmt: skip
    team = teams.create_team(
        project_cwd=str(tmp_path), strategy="balanced", lead=lead, team_id=TEAM_HEX, now=NOW
    )
    m, _ = teams.reserve_slot(
        team.team_id, role="explore", agent="claude", max_agents=2, snap=Snapshot(NOW), tmux=None,
        now=NOW,
    )  # fmt: skip
    assert m is not None
    teams.activate_member(
        team.team_id, m.member_id, pane="%9", tty="/dev/ttys009", root_pid=900, started_at=NOW,
        prompt_marker="", worktree_path=str(tmp_path / "wt"), branch="caseback/abc",
        base_commit="deadbeef",
    )  # fmt: skip
    killed: list[str] = []
    closed_pids: list[int] = []

    class ClosingAgent(StubAgent):
        def close(self, session: Session) -> str | None:
            closed_pids.append(session.pid)
            return None

    def run_tmux(args: list[str]) -> str | None:
        if args[:2] == ["kill-pane", "-t"]:
            killed.append(args[2])
            return ""
        if args[:2] == ["display-message", "-p"]:
            if "%9" in killed:
                return None
            if args[-1] == "#{pane_dead}":
                return "0"
            if "#{pane_tty}" in args[-1]:
                return "/dev/ttys009\t900\t0\t0\t0\t1"
            if "#{pane_pid}" in args[-1]:
                return "0\t900"
        return ""

    tmux = Tmux(run=run_tmux, ttys=lambda pids: {901: "/dev/ttys009"})
    s_live = Session(
        "claude", "Claude Code", "c-ret", 901, str(tmp_path), Status.IDLE, "idle", True,
        NOW + 1, NOW + 2,
        activity=Activity(
            last_prompt="Inspect", last_prompt_at=NOW + 1, last_response="All good.",
            last_response_at=NOW + 2,
        ),
    )  # fmt: skip
    snap = Snapshot(NOW + 3, [s_live])

    # Active member cannot be retired without --force.
    reloaded = teams.load_team(team.team_id)
    assert reloaded is not None
    active_snap = Snapshot(
        NOW + 3,
        [
            replace(
                s_live,
                status=Status.BUSY,
                raw_status="busy",
                activity=Activity(last_prompt="x", last_prompt_at=NOW + 1),
            )
        ],
    )
    blocked_retire = teams.retire_member(
        team.team_id, m.member_id, agents=[ClosingAgent("claude", "Claude Code")],
        snap=active_snap, tmux=tmux, force=False, now=NOW + 3,
        is_alive=lambda pid: "%9" not in killed, is_descendant=lambda p, r: (p, r) == (901, 900),
    )  # fmt: skip
    assert not blocked_retire.ok
    assert blocked_retire.error_code == "member_active"

    # Once done, team_status shows 2/2 slots and 1 retirable, and dry_run fails with retire hint.
    st_full = teams.team_status(
        teams.load_team(team.team_id) or team,
        snap,
        tmux,
        cfg=cfg,
        is_descendant=lambda p, r: (p, r) == (901, 900),
        is_alive=lambda pid: "%9" not in killed,
    )
    assert st_full.slots_used == 2
    assert st_full.slots_available == 0
    assert st_full.retirable == (m.member_id,)

    full_dry = teams.delegate(
        teams.load_team(team.team_id) or team,
        agents,
        snap,
        "Second task",
        role="explore",
        cfg=cfg,
        tmux=tmux,
        dry_run=True,
        now=NOW + 3,
        which=str,
        is_alive=lambda pid: "%9" not in killed,
    )
    assert not full_dry.ok
    assert full_dry.error_code == "capacity_reached"
    assert f"caseback team retire {m.member_id}" in full_dry.reason

    # Retiring closes pane & frees slot while preserving final_reply and worktree metadata.
    retired = teams.retire_member(
        team.team_id,
        m.member_id,
        agents=[ClosingAgent("claude", "Claude Code")],
        snap=snap,
        tmux=tmux,
        now=NOW + 3,
        is_alive=lambda pid: "%9" not in killed,
        is_descendant=lambda p, r: (p, r) == (901, 900),
    )
    assert retired.ok
    assert retired.slot_freed is True
    assert killed == ["%9"]
    assert closed_pids == [901]

    after_team = teams.load_team(team.team_id)
    assert after_team is not None
    after_member = after_team.member(m.member_id)
    assert after_member is not None
    assert after_member.final_reply == "All good."
    assert after_member.worktree_path == str(tmp_path / "wt")
    assert after_member.branch == "caseback/abc"

    # Dry run now succeeds because slot 2/2 was freed.
    open_dry = teams.delegate(
        after_team,
        agents,
        snap,
        "Second task",
        role="explore",
        cfg=cfg,
        tmux=tmux,
        dry_run=True,
        now=NOW + 4,
        which=str,
        is_alive=lambda pid: False,
    )
    assert open_dry.ok


def test_wait_for_team_any_returns_on_first_completion_or_input(tmp_path: Path) -> None:
    lead = teams.LeadRecord(
        server="", pane="%1", tty="/dev/ttys001", root_pid=199, started_at=NOW,
        session_key=LEAD_KEY, agent="antigravity",
    )  # fmt: skip
    team = teams.create_team(
        project_cwd=str(tmp_path), strategy="balanced", lead=lead, team_id=TEAM_HEX, now=NOW
    )
    m1, _ = teams.reserve_slot(
        team.team_id, role="explore", agent="claude", max_agents=4, snap=Snapshot(NOW), tmux=None,
        now=NOW,
    )  # fmt: skip
    m2, _ = teams.reserve_slot(
        team.team_id, role="explore", agent="codex", max_agents=4, snap=Snapshot(NOW), tmux=None,
        now=NOW,
    )  # fmt: skip
    assert m1 is not None
    assert m2 is not None
    teams.activate_member(
        team.team_id,
        m1.member_id,
        pane="%2",
        tty="/dev/ttys002",
        root_pid=200,
        started_at=NOW,
        prompt_marker="",
    )
    teams.activate_member(
        team.team_id,
        m2.member_id,
        pane="%3",
        tty="/dev/ttys003",
        root_pid=300,
        started_at=NOW,
        prompt_marker="",
    )
    tmux = Tmux(
        run=lambda args: (
            "0\t200"
            if args[:2] == ["display-message", "-p"] and "%2" in args
            else ("0\t300" if args[:2] == ["display-message", "-p"] and "%3" in args else "")
        ),
        ttys=lambda pids: {201: "/dev/ttys002", 301: "/dev/ttys003"},
    )
    calls = 0

    def load(at: float) -> Snapshot:
        nonlocal calls
        calls += 1
        s1 = Session(
            "claude", "Claude Code", "c1", 201, str(tmp_path),
            Status.IDLE if calls >= 2 else Status.BUSY, "", True, NOW + 1, NOW + 2,
            activity=Activity(
                last_prompt="q1", last_prompt_at=NOW + 1,
                last_response="Answer 1" if calls >= 2 else "",
                last_response_at=NOW + 2 if calls >= 2 else 0.0,
            ),
        )  # fmt: skip
        s2 = Session(
            "codex", "Codex CLI", "x1", 301, str(tmp_path), Status.BUSY, "busy", True,
            NOW + 1, NOW + 2, activity=Activity(last_prompt="q2", last_prompt_at=NOW + 1),
        )  # fmt: skip
        return Snapshot(at, [s1, s2])

    res = teams.wait_for_team(
        team.team_id,
        load=load,
        tmux=tmux,
        any_member=True,
        timeout=5.0,
        interval=0.05,
        diff_reader=lambda f, b: None,
        is_descendant=lambda p, r: (p, r) in {(201, 200), (301, 300)},
    )
    assert res.ok
    assert len(res.completed) == 1
    assert res.completed[0].member_id == m1.member_id
    assert res.completed[0].response == "Answer 1"


def test_team_doctor_surfaces_unreadable_config_and_healthy_setup(tmp_path: Path) -> None:
    bad_cfg = config.RoutingConfig(warnings=("can't read it (Operation not permitted)",))
    report = teams.team_doctor(
        teams.CallerIdentity("human"),
        [StubAgent("claude", "Claude Code")],
        Snapshot(NOW),
        Tmux(run=lambda args: None),
        bad_cfg,
        cwd=str(tmp_path),
        executable="/usr/local/bin/caseback",
        now=NOW,
        which=str,
    )
    assert not report.ok
    by_name = {c.name: c for c in report.checks}
    assert not by_name["config"].ok
    assert "sandbox" in (by_name["config"].hint or "").lower()
    assert not by_name["tmux"].ok
    assert report.to_dict()["executable"] == "/usr/local/bin/caseback"
