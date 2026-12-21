"""Caseback Teams: identity, opt-in guardrails, eligibility, and approval enforcement.

Operational team state lives under `~/.cache/caseback/teams/<team_id>/` (0o700 dir,
0o600 files), completely separate from optional learning history. Every state write
and slot reservation takes a brief per-team lock and releases it before waiting on
the dashboard or any teammate.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any

from caseback import config, events, gitdiff, learning, route, worktrees
from caseback.agents.base import AGENT_ID, Agent, clean_prompt, prompt_too_large
from caseback.agents.io import cache_path, lock_file, read_json
from caseback.agents.process import (
    ancestors,
    descends_from,
    pid_alive,
    run_ps,
    same_start,
    start_time,
)
from caseback.model import Session, Snapshot, Status, WaitReason
from caseback.ui.text import clean
from caseback.ui.tmux import ROLE_TAG, SESSION_KEY, TEAM_ID, Pane, Start, Tmux, shell_line

SCHEMA_VERSION = 1
RESERVATION_TTL = 120.0  # seconds before an unconfirmed reservation expires
APPROVAL_TIMEOUT = 300.0
DEFAULT_RESULT_TIMEOUT = 600.0
LAUNCH_CLOCK_SLACK = 10.0  # tolerance between pane launch time and session.started_at
MEMBER_ID = re.compile(r"^[a-z][a-z0-9_-]{0,31}-[1-9][0-9]*$")
CODEX_HOST_VERBS = frozenset({"app-server", "exec-server"})
ROLE_PREFIX = {
    "code": "developer",
    "explore": "explorer",
    "review": "reviewer",
    "plan": "planner",
    "default": "teammate",
}

AncestorsFn = Callable[[int], list[int]]
ProcessArgsFn = Callable[[Sequence[int]], dict[int, list[str]]]
StartTimeFn = Callable[[int], float | None]
DescendsFn = Callable[[int, int], bool]
AliveFn = Callable[[int], bool]
WorktreePlanner = Callable[[str], worktrees.Worktree]
LoadSnapshot = Callable[[float], Snapshot]
StatusCallback = Callable[[str], None]
DiffReader = Callable[[str, str], gitdiff.Changes | None]


def new_team_id() -> str:
    return secrets.token_hex(16)


def teams_root() -> Path:
    return cache_path("teams", "").parent / "teams"


def team_dir(team_id: str) -> Path:
    if not TEAM_ID.fullmatch(team_id):
        raise ValueError(f"invalid team id: {team_id!r}")
    return cache_path("teams", team_id)


def state_path(team_id: str) -> Path:
    return team_dir(team_id) / "team.json"


def approval_path(team_id: str, request_id: str) -> Path:
    if not TEAM_ID.fullmatch(request_id):
        raise ValueError(f"invalid request id: {request_id!r}")
    return team_dir(team_id) / "approvals" / f"{request_id}.json"


def _write_private_json(path: Path, payload: object) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        tmp = Path(out.name)
        try:
            out.write(json.dumps(payload, indent=2).encode("utf-8"))
            out.close()
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)


@dataclass
class LeadRecord:
    server: str
    pane: str
    tty: str
    root_pid: int
    started_at: float
    session_key: str
    agent: str
    model: str = ""
    effort: str = ""
    read_only: bool = False
    cwd: str = ""  # Lead's actual working directory (e.g. its worktree when started with Ctrl-G)


@dataclass
class MemberRecord:
    member_id: str
    role: str
    agent: str
    model: str = ""
    effort: str = ""
    read_only: bool = False
    status: str = "reserved"  # reserved, launching, running, done, failed, cancelled
    pane: str = ""
    tty: str = ""
    root_pid: int = 0
    started_at: float = 0.0
    session_key: str = ""
    worktree_path: str = ""
    branch: str = ""
    base_commit: str = ""
    created_at: float = 0.0
    expires_at: float = 0.0
    prompt_marker: str = ""
    turn_prompt_at: float = 0.0
    final_reply: str = ""
    final_reply_at: float = 0.0
    provider_error: bool = False
    error: str = ""
    retired: bool = False


@dataclass
class TeamRecord:
    team_id: str
    created_at: float
    project_cwd: str
    strategy: str
    read_only: bool
    lead: LeadRecord
    members: list[MemberRecord] = field(default_factory=list)
    schema_version: int = SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: object) -> TeamRecord | None:
        if not isinstance(data, dict):
            return None
        team_id = data.get("team_id")
        if not isinstance(team_id, str) or not TEAM_ID.fullmatch(team_id):
            return None
        lead_raw = data.get("lead")
        if not isinstance(lead_raw, dict):
            return None
        try:
            lead = LeadRecord(
                server=str(lead_raw.get("server", "")),
                pane=str(lead_raw.get("pane", "")),
                tty=str(lead_raw.get("tty", "")),
                root_pid=int(lead_raw.get("root_pid", 0)),
                started_at=float(lead_raw.get("started_at", 0.0)),
                session_key=str(lead_raw.get("session_key", "")),
                agent=str(lead_raw.get("agent", "")),
                model=str(lead_raw.get("model", "")),
                effort=str(lead_raw.get("effort", "")),
                read_only=bool(lead_raw.get("read_only", False)),
                cwd=str(lead_raw.get("cwd", "")),
            )
            members: list[MemberRecord] = []
            for item in data.get("members", []):
                if not isinstance(item, dict):
                    continue
                member_id = str(item.get("member_id", ""))
                if not MEMBER_ID.fullmatch(member_id):
                    continue
                members.append(
                    MemberRecord(
                        member_id=member_id,
                        role=str(item.get("role", "")),
                        agent=str(item.get("agent", "")),
                        model=str(item.get("model", "")),
                        effort=str(item.get("effort", "")),
                        read_only=bool(item.get("read_only", False)),
                        status=str(item.get("status", "reserved")),
                        pane=str(item.get("pane", "")),
                        tty=str(item.get("tty", "")),
                        root_pid=int(item.get("root_pid", 0)),
                        started_at=float(item.get("started_at", 0.0)),
                        session_key=str(item.get("session_key", "")),
                        worktree_path=str(item.get("worktree_path", "")),
                        branch=str(item.get("branch", "")),
                        base_commit=str(item.get("base_commit", "")),
                        created_at=float(item.get("created_at", 0.0)),
                        expires_at=float(item.get("expires_at", 0.0)),
                        prompt_marker=str(item.get("prompt_marker", "")),
                        turn_prompt_at=float(item.get("turn_prompt_at", 0.0)),
                        final_reply=str(item.get("final_reply", "")),
                        final_reply_at=float(item.get("final_reply_at", 0.0)),
                        provider_error=bool(item.get("provider_error", False)),
                        error=str(item.get("error", "")),
                        retired=bool(item.get("retired", False)),
                    )
                )
            return cls(
                schema_version=int(data.get("schema_version", SCHEMA_VERSION)),
                team_id=team_id,
                created_at=float(data.get("created_at", 0.0)),
                project_cwd=str(data.get("project_cwd", "")),
                strategy=str(data.get("strategy", "balanced")),
                read_only=bool(data.get("read_only", False)),
                lead=lead,
                members=members,
            )
        except (TypeError, ValueError):
            return None

    def member(self, member_id: str) -> MemberRecord | None:
        return next((m for m in self.members if m.member_id == member_id), None)


def create_team(
    *,
    project_cwd: str,
    strategy: str,
    lead: LeadRecord,
    team_id: str = "",
    now: float | None = None,
) -> TeamRecord:
    """Create and persist a new team under `~/.cache/caseback/teams/<id>/team.json`."""
    tid = team_id or new_team_id()
    if not TEAM_ID.fullmatch(tid):
        raise ValueError(f"invalid team id: {tid!r}")
    record = TeamRecord(
        team_id=tid,
        created_at=time.time() if now is None else now,
        project_cwd=project_cwd,
        strategy=strategy or "balanced",
        read_only=lead.read_only,
        lead=lead,
    )
    path = state_path(tid)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with lock_file(path):
        _write_private_json(path, record.to_dict())
    return record


def load_team(team_id: str) -> TeamRecord | None:
    if not TEAM_ID.fullmatch(team_id):
        return None
    return TeamRecord.from_dict(read_json(state_path(team_id)))


def list_teams() -> list[TeamRecord]:
    root = cache_path("teams", "dummy").parent
    if not root.is_dir():
        return []
    found: list[TeamRecord] = []
    try:
        entries = sorted(root.iterdir())
    except OSError:
        return []
    for child in entries:
        if child.is_dir() and TEAM_ID.fullmatch(child.name):
            rec = load_team(child.name)
            if rec is not None:
                found.append(rec)
    return found


def bind_lead_session(team_id: str, session: Session, pane: Pane) -> TeamRecord | None:
    """Attach the Lead's provider session key once identified, under the team lock."""
    if not (
        TEAM_ID.fullmatch(team_id)
        and has_permanent_session_key(session)
        and SESSION_KEY.fullmatch(session.key)
    ):
        return None
    path = state_path(team_id)
    if not path.exists():
        return None
    with lock_file(path):
        team = load_team(team_id)
        if team is None:
            return None
        lead = team.lead
        if (
            pane.id != lead.pane
            or (lead.tty and pane.tty != lead.tty)
            or session.agent != lead.agent
            or (lead.session_key and lead.session_key != session.key)
        ):
            return None
        if not lead.session_key:
            lead.session_key = session.key
            _write_private_json(path, team.to_dict())
        return team


# ── Slot accounting and per-team reservation lock ────────────────────────────


def has_permanent_session_key(session: Session) -> bool:
    """True once the provider has assigned a real conversation ID (not a temporary PID key)."""
    return bool(session.session_id)


def _member_occupies_slot(
    member: MemberRecord,
    live_keys: set[str],
    tmux: Tmux | None,
    now: float,
    is_alive: AliveFn,
) -> bool:
    """True if `member` currently occupies a team capacity slot.

    Reservation lifetime, delegated-turn outcome (`done`/`failed`/`cancelled`), and
    process/pane lifetime are tracked separately: any launched teammate (including a
    completed, failed, or superseded turn) still occupies a slot until its session,
    pane, and process exit. Reservations that never launched have no pane/session/pid.
    """
    if member.status in ("reserved", "launching"):
        return member.expires_at <= 0 or member.expires_at > now
    if member.retired:
        return (member.root_pid > 0 and is_alive(member.root_pid)) or bool(
            tmux is not None and member.pane and tmux.pane_alive(member.pane)
        )
    if member.session_key and member.session_key in live_keys:
        return True
    pane_live = False
    if tmux is not None and member.pane:
        pane_pid = tmux.pane_pid(member.pane)
        pane_live = (
            (member.root_pid <= 0 or pane_pid == member.root_pid)
            if pane_pid > 0
            else (member.pane in tmux.layout or tmux.pane_alive(member.pane))
        )
    return pane_live or (member.root_pid > 0 and is_alive(member.root_pid))


def retirable_members(
    team: TeamRecord,
    snap: Snapshot,
    tmux: Tmux | None,
    *,
    now: float,
    is_alive: AliveFn = pid_alive,
) -> tuple[str, ...]:
    """Finished teammates (`done`/`failed`/`cancelled`) that still occupy a capacity slot."""
    live_keys = {s.key for s in snap.sessions if s.alive}
    return tuple(
        m.member_id
        for m in team.members
        if m.status in ("done", "failed", "cancelled")
        and _member_occupies_slot(m, live_keys, tmux, now, is_alive)
    )


def active_slots(
    team: TeamRecord,
    snap: Snapshot,
    tmux: Tmux | None,
    *,
    now: float,
    is_alive: AliveFn = pid_alive,
) -> int:
    """Count Lead (1) + live teammates + unexpired reservations."""
    live_keys = {s.key for s in snap.sessions if s.alive}
    teammates = sum(
        1 for m in team.members if _member_occupies_slot(m, live_keys, tmux, now, is_alive)
    )
    return 1 + teammates


def _next_member_id(team: TeamRecord, role: str) -> str:
    prefix = ROLE_PREFIX.get(role, role if ROLE_TAG.fullmatch(role) else "teammate")
    used = {m.member_id for m in team.members}
    index = 1
    while f"{prefix}-{index}" in used:
        index += 1
    return f"{prefix}-{index}"


def reserve_slot(
    team_id: str,
    *,
    role: str,
    agent: str,
    model: str = "",
    effort: str = "",
    read_only: bool = False,
    max_agents: int,
    snap: Snapshot,
    tmux: Tmux | None,
    now: float | None = None,
    ttl: float = RESERVATION_TTL,
    is_alive: AliveFn = pid_alive,
) -> tuple[MemberRecord | None, str]:
    """Atomically reserve one slot under a brief per-team lock. Never wait under the lock."""
    at = time.time() if now is None else now
    path = state_path(team_id)
    with lock_file(path):
        team = load_team(team_id)
        if team is None:
            return None, f"team {team_id} not found"
        # Reap expired reservations before checking capacity.
        for member in team.members:
            if (
                member.status in ("reserved", "launching")
                and member.expires_at > 0
                and member.expires_at <= at
            ):
                member.status = "cancelled"
        used = active_slots(team, snap, tmux, now=at, is_alive=is_alive)
        if used >= max_agents:
            return (
                None,
                f"team capacity reached ({used}/{max_agents} agents active or reserved)",
            )
        member = MemberRecord(
            member_id=_next_member_id(team, role),
            role=role,
            agent=agent,
            model=model,
            effort=effort,
            read_only=read_only,
            status="reserved",
            created_at=at,
            expires_at=at + max(ttl, 1.0),
        )
        team.members.append(member)
        _write_private_json(path, team.to_dict())
        return member, ""


def release_slot(team_id: str, member_id: str, *, status: str = "cancelled") -> bool:
    """Release a reserved/failed slot under the per-team lock."""
    path = state_path(team_id)
    if not path.exists():
        return False
    with lock_file(path):
        team = load_team(team_id)
        if team is None:
            return False
        member = team.member(member_id)
        if member is None:
            return False
        member.status = status
        member.expires_at = 0.0
        _write_private_json(path, team.to_dict())
        return True


# ── Caller identity & verification ───────────────────────────────────────────


def process_args(pids: Sequence[int]) -> dict[int, list[str]]:
    """Command-line words for each pid, from `ps`."""
    wanted = [str(p) for p in pids if p > 0]
    if not wanted:
        return {}
    out: dict[int, list[str]] = {}
    text = run_ps(["ps", "-o", "pid=,args=", "-p", ",".join(wanted)])
    for line in text.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) == 2 and parts[0].isdigit():
            out[int(parts[0])] = parts[1].split()
    return out


def _is_codex_host(argv: Sequence[str]) -> bool:
    """True if `argv` is a Codex shared host server (`codex app-server` / `exec-server`)."""
    if not argv:
        return False
    exe = Path(argv[0]).name
    if exe != "codex" and not any(Path(word).name == "codex" for word in argv[:3]):
        return False
    return any(word in CODEX_HOST_VERBS for word in argv[1:5])


def _cwd_within(child: str, root: str) -> bool:
    if not child or not root:
        return False
    try:
        c = Path(child).resolve()
        r = Path(root).resolve()
        return c == r or r in c.parents
    except (OSError, RuntimeError, ValueError):
        return False


@dataclass(frozen=True)
class CallerIdentity:
    """Who invoked a Caseback CLI command, and how strongly that identity is proven."""

    via: str  # "pid", "shared_server", "env", "human"
    session: Session | None = None
    verified: bool = False  # True only when proven strongly enough to authorise a launch
    reason: str = ""
    host_pids: tuple[int, ...] = ()


def _identify_shared_server(
    named: Sequence[Session],
    codex_hosts: tuple[int, ...],
    *,
    caller_cwd: str,
    known_sessions: Mapping[str, str] | None,
) -> CallerIdentity:
    codex_named = [s for s in named if s.agent == "codex"]
    if len(codex_named) != 1:
        return CallerIdentity(
            "shared_server",
            session=None,
            verified=False,
            reason=(
                "command runs under a shared Codex server without a unique live "
                "CODEX_THREAD_ID session"
            ),
            host_pids=codex_hosts,
        )
    cand = codex_named[0]
    problem = ""
    active_turn = cand.status is Status.BUSY or bool(
        cand.activity
        and cand.activity.last_prompt_at > 0
        and cand.activity.last_prompt_at
        > max(cand.activity.last_response_at, cand.activity.last_turn_end)
    )
    if known_sessions is not None and known_sessions.get(cand.key) in ("unknown", "guessed"):
        problem = "Codex session-to-pane mapping is uncertain"
    elif not active_turn:
        problem = "claimed Codex session is not actively running a turn"
    elif not _cwd_within(caller_cwd, cand.cwd):
        problem = "command working directory does not match the claimed Codex session"
    return CallerIdentity(
        "shared_server",
        session=cand,
        verified=not problem,
        reason=problem,
        host_pids=codex_hosts,
    )


def identify_caller(
    sessions: Sequence[Session],
    *,
    my_pid: int,
    env_keys: Sequence[str] = (),
    caller_cwd: str = "",
    ancestors_of: AncestorsFn = ancestors,
    args_of: ProcessArgsFn = process_args,
    known_sessions: Mapping[str, str] | None = None,
) -> CallerIdentity:
    """Resolve who invoked this command.

    1. Process ancestry matching a live session PID is authoritative (`via="pid"`).
    2. A Codex shared-server ancestor (`codex app-server` / `exec-server`) is NEVER
       treated as a human terminal; it requires `CODEX_THREAD_ID` plus independent
       evidence (unambiguous mapping, active turn, and matching working directory).
    3. An environment variable alone (`via="env"`) is never sufficient to authorise a
       delegation launch.
    """
    live = [s for s in sessions if s.alive]
    by_pid = {s.pid: s for s in live if s.pid > 0}
    chain = ancestors_of(my_pid) if my_pid > 0 else []

    for pid in chain:
        if pid in by_pid:
            return CallerIdentity("pid", session=by_pid[pid], verified=True)

    argv_map = args_of(chain) if chain else {}
    codex_hosts = tuple(pid for pid in chain if _is_codex_host(argv_map.get(pid, ())))
    named = [s for s in live if s.key in env_keys]

    if codex_hosts:
        return _identify_shared_server(
            named, codex_hosts, caller_cwd=caller_cwd, known_sessions=known_sessions
        )
    if len(named) == 1:
        return CallerIdentity(
            "env",
            session=named[0],
            verified=False,
            reason="environment variable alone cannot authorise a team launch",
        )
    if len(named) > 1:
        return CallerIdentity(
            "env",
            session=None,
            verified=False,
            reason="multiple sessions match environment variables",
        )
    return CallerIdentity("human", session=None, verified=False)


@dataclass(frozen=True)
class LeadVerification:
    ok: bool
    team: TeamRecord | None = None
    session: Session | None = None
    pane_id: str = ""
    error_code: str = ""
    reason: str = ""


def _verify_lead_tags(tmux: Tmux, pane_id: str) -> tuple[str, LeadVerification | None]:
    tags = tmux.pane_tags.get(pane_id)
    error: tuple[str, str] | None = None
    if tags is None or not tags.team:
        error = ("not_in_team", "caller session is not part of a Caseback team")
    elif not TEAM_ID.fullmatch(tags.team):
        error = ("malformed_tags", "pane has a malformed @caseback-team tag")
    elif tags.parent and SESSION_KEY.fullmatch(tags.parent):
        error = ("depth_exceeded", "teammates cannot delegate further (max_depth = 1)")
    elif tags.parent:
        error = ("malformed_tags", "pane has a malformed @caseback-parent tag")
    elif tags.role and not ROLE_TAG.fullmatch(tags.role):
        error = ("malformed_tags", "pane has a malformed @caseback-role tag")
    if error is not None:
        return "", LeadVerification(False, error_code=error[0], reason=error[1])
    assert tags is not None
    return tags.team, None


def _verify_lead_record(
    team: TeamRecord,
    session: Session,
    pane_id: str,
    pane_tty: str,
    tmux: Tmux,
    *,
    is_descendant: DescendsFn,
    proc_start: StartTimeFn,
) -> LeadVerification | None:
    server = tmux.server_id()
    state = tmux.pane_state(pane_id)
    error: tuple[str, str] | None = None
    if team.lead.server and server and team.lead.server != server:
        error = ("wrong_server", "caller tmux server does not match the recorded Lead")
    elif team.lead.pane and pane_id != team.lead.pane:
        error = ("pane_mismatch", "caller pane does not match the recorded Lead pane")
    elif team.lead.tty and pane_tty != team.lead.tty:
        error = ("tty_mismatch", "caller pane TTY does not match the recorded Lead")
    elif team.lead.agent and session.agent != team.lead.agent:
        error = ("agent_mismatch", "caller provider does not match the recorded Lead")
    elif state is None or state.dead or state.tty != pane_tty:
        error = ("stale_pane", "Lead tmux pane is no longer live")
    elif team.lead.root_pid > 0 and state.pid != team.lead.root_pid:
        error = ("replaced_pane", "Lead pane process has been replaced")
    elif team.lead.root_pid > 0 and not is_descendant(session.pid, team.lead.root_pid):
        error = ("replaced_session", "caller process does not descend from the recorded Lead pane")
    elif team.lead.session_key and session.key != team.lead.session_key:
        error = ("session_mismatch", "caller session does not match the recorded Lead session")
    elif team.lead.started_at > 0:
        started = proc_start(team.lead.root_pid if team.lead.root_pid > 0 else session.pid)
        if started is not None and not same_start(team.lead.started_at, started):
            error = ("replaced_session", "Lead process start time does not match the recorded Lead")
    if error is not None:
        return LeadVerification(False, error_code=error[0], reason=error[1])
    return None


def verify_lead(
    caller: CallerIdentity,
    snap: Snapshot,
    tmux: Tmux,
    cfg: config.RoutingConfig,
    *,
    is_descendant: DescendsFn = descends_from,
    proc_start: StartTimeFn = start_time,
    allow_shared_server_lead: bool = True,
) -> LeadVerification:
    """Verify `caller` is the live, untampered Lead of an active team.

    A supplied team ID, role, or `--from` never grants authority: team identity is
    derived strictly from the verified caller's live tmux pane and recorded Lead state.
    """
    pre_error: tuple[str, str] | None = None
    if not cfg.teams.enabled:
        pre_error = (
            "teams_disabled",
            f"teams are off until {config.config_path()} has [teams] enabled = true",
        )
    elif not caller.verified or caller.session is None:
        pre_error = ("unverified_caller", caller.reason or "caller is not a verified live Lead")
    elif caller.via == "shared_server" and not allow_shared_server_lead:
        pre_error = (
            "shared_server_lead_unsupported",
            "shared-server providers cannot act as Lead without verified link",
        )
    elif not tmux.running:
        pre_error = ("no_tmux", "caseback team needs tmux")
    if pre_error is not None:
        return LeadVerification(False, error_code=pre_error[0], reason=pre_error[1])

    assert caller.session is not None
    session = caller.session
    pane = tmux.panes.get(session.key)
    if sum(1 for s in snap.sessions if s.alive and s.key == session.key) != 1 or pane is None:
        return (
            LeadVerification(
                False,
                error_code="ambiguous_session",
                reason="caller session is closed or open in multiple processes",
            )
            if sum(1 for s in snap.sessions if s.alive and s.key == session.key) != 1
            else LeadVerification(
                False, error_code="no_pane", reason="caller session is not running in a tmux pane"
            )
        )
    team_id, tag_err = _verify_lead_tags(tmux, pane.id)
    if tag_err is not None:
        return tag_err
    team = load_team(team_id)
    if team is None:
        return LeadVerification(
            False, error_code="unknown_team", reason="team record not found for this pane"
        )
    rec_err = _verify_lead_record(
        team,
        session,
        pane.id,
        pane.tty,
        tmux,
        is_descendant=is_descendant,
        proc_start=proc_start,
    )
    if rec_err is None and not team.lead.session_key and has_permanent_session_key(session):
        team = bind_lead_session(team.team_id, session, pane)
        if team is None:
            return LeadVerification(
                False,
                error_code="session_mismatch",
                reason="could not bind the recorded Lead session",
            )
    return rec_err or LeadVerification(True, team=team, session=session, pane_id=pane.id)


def _ask_pane_problem(session: Session, snap: Snapshot, tmux: Tmux | None) -> str:
    if tmux is None:
        return ""
    if not tmux.running:
        tmux.refresh(snap.sessions)
    pane = tmux.panes.get(session.key)
    tags = tmux.pane_tags.get(pane.id) if pane is not None else None
    if tags is None:
        return ""
    if tags.team and not TEAM_ID.fullmatch(tags.team):
        return "pane has malformed @caseback-team metadata; direct caseback ask refused"
    if tags.parent and not SESSION_KEY.fullmatch(tags.parent):
        return "pane has malformed @caseback-parent metadata; direct caseback ask refused"
    if tags.team:
        return (
            "teammates cannot launch sessions directly via caseback ask (max_depth = 1)"
            if tags.parent
            else "team Leads must use caseback team delegate so team limits and approvals apply"
        )
    return ""


def _ask_recorded_problem(session_key: str) -> str:
    for team in list_teams():
        if team.lead.session_key == session_key:
            return "team Leads must use caseback team delegate so team limits and approvals apply"
        if any(m.session_key == session_key for m in team.members):
            return "teammates cannot launch sessions directly via caseback ask (max_depth = 1)"
    return ""


def _team_has_active_codex(
    team: TeamRecord,
    live_keys: set[str],
    tmux: Tmux | None,
    *,
    now: float,
    is_alive: AliveFn,
) -> bool:
    if team.lead.agent == "codex":
        if team.lead.session_key and team.lead.session_key in live_keys:
            return True
        if tmux is not None and team.lead.pane:
            pane_pid = tmux.pane_pid(team.lead.pane)
            if pane_pid > 0 and (team.lead.root_pid <= 0 or pane_pid == team.lead.root_pid):
                return True
            if pane_pid == 0 and (team.lead.pane in tmux.layout or tmux.pane_alive(team.lead.pane)):
                return True
        if team.lead.root_pid > 0 and is_alive(team.lead.root_pid):
            return True
    return any(
        m.agent == "codex" and _member_occupies_slot(m, live_keys, tmux, now, is_alive)
        for m in team.members
    )


def _ask_ancestor_pane_problem(
    my_pid: int,
    tmux: Tmux | None,
    *,
    ancestors_of: AncestorsFn,
) -> str:
    """Defense-in-depth: block `caseback ask` from any pane carrying `@caseback-team`."""
    if tmux is None or not tmux.running:
        return ""
    chain = set(ancestors_of(my_pid))
    if not chain:
        return ""
    for pane_id, tags in tmux.pane_tags.items():
        if not (tags.team or tags.parent):
            continue
        root_pid = tmux.pane_pid(pane_id)
        if root_pid > 0 and root_pid in chain:
            if tags.team and not TEAM_ID.fullmatch(tags.team):
                return "pane has malformed @caseback-team metadata; direct caseback ask refused"
            if tags.parent and not SESSION_KEY.fullmatch(tags.parent):
                return "pane has malformed @caseback-parent metadata; direct caseback ask refused"
            if tags.team:
                return (
                    "teammates cannot launch sessions directly via caseback ask (max_depth = 1)"
                    if tags.parent
                    else "team Leads must use caseback team delegate so team limits and "
                    "approvals apply"
                )
    return ""


def check_ask_caller(
    snap: Snapshot,
    tmux: Tmux | None,
    *,
    my_pid: int,
    env_keys: Sequence[str] = (),
    caller_cwd: str = "",
    ancestors_of: AncestorsFn = ancestors,
    args_of: ProcessArgsFn = process_args,
    known_sessions: Mapping[str, str] | None = None,
    now: float | None = None,
    is_alive: AliveFn = pid_alive,
) -> str:
    """Enforce team boundaries on direct `caseback ask` calls.

    Returns `""` for ordinary non-team callers, or a clear refusal reason when a
    teammate (or team Lead, or unverified Codex shared-server process while a team
    has an active Codex member) tries to bypass `caseback team` via direct `caseback ask`.
    """
    if my_pid <= 0:
        return ""
    at = snap.taken_at if now is None else now
    caller = identify_caller(
        snap.sessions,
        my_pid=my_pid,
        env_keys=env_keys,
        caller_cwd=caller_cwd,
        ancestors_of=ancestors_of,
        args_of=args_of,
        known_sessions=known_sessions,
    )
    if caller.via == "shared_server" and not caller.verified:
        if tmux is not None and not tmux.running:
            tmux.refresh(snap.sessions)
        live_keys = {s.key for s in snap.sessions if s.alive}
        has_active_codex = any(
            _team_has_active_codex(t, live_keys, tmux, now=at, is_alive=is_alive)
            for t in list_teams()
        )
        return (
            "cannot verify Codex caller while a team is active; "
            "direct caseback ask is blocked to enforce team rules"
            if has_active_codex
            else ""
        )
    if caller.via == "human" or caller.session is None:
        if tmux is not None and not tmux.running:
            tmux.refresh(snap.sessions)
        return _ask_ancestor_pane_problem(my_pid, tmux, ancestors_of=ancestors_of)
    return _ask_pane_problem(caller.session, snap, tmux) or _ask_recorded_problem(
        caller.session.key
    )


# ── Approval binding and single-consumer state ───────────────────────────────


def request_fingerprint(
    *,
    team_id: str,
    role: str,
    agent: str,
    model: str,
    effort: str,
    read_only: bool,
    cwd: str,
    worktree_path: str,
    branch: str,
    prompt: str,
) -> str:
    payload = json.dumps(
        [team_id, role, agent, model, effort, read_only, cwd, worktree_path, branch, prompt],
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


@dataclass
class ApprovalRequest:
    request_id: str
    team_id: str
    member_id: str
    role: str
    agent: str
    agent_name: str
    model: str
    effort: str
    read_only: bool
    cwd: str
    worktree_path: str
    branch: str
    prompt: str
    reason: str
    fingerprint: str
    created_at: float
    expires_at: float
    status: str = "pending"  # pending, approved, denied, expired
    decided_by: str = ""
    decided_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: object) -> ApprovalRequest | None:
        if not isinstance(data, dict):
            return None
        rid = data.get("request_id")
        tid = data.get("team_id")
        if not (
            isinstance(rid, str)
            and TEAM_ID.fullmatch(rid)
            and isinstance(tid, str)
            and TEAM_ID.fullmatch(tid)
        ):
            return None
        try:
            return cls(
                request_id=rid,
                team_id=tid,
                member_id=str(data.get("member_id", "")),
                role=str(data.get("role", "")),
                agent=str(data.get("agent", "")),
                agent_name=str(data.get("agent_name", "")),
                model=str(data.get("model", "")),
                effort=str(data.get("effort", "")),
                read_only=bool(data.get("read_only", False)),
                cwd=str(data.get("cwd", "")),
                worktree_path=str(data.get("worktree_path", "")),
                branch=str(data.get("branch", "")),
                prompt=str(data.get("prompt", "")),
                reason=str(data.get("reason", "")),
                fingerprint=str(data.get("fingerprint", "")),
                created_at=float(data.get("created_at", 0.0)),
                expires_at=float(data.get("expires_at", 0.0)),
                status=str(data.get("status", "pending")),
                decided_by=str(data.get("decided_by", "")),
                decided_at=float(data.get("decided_at", 0.0)),
            )
        except (TypeError, ValueError):
            return None


def create_approval(
    *,
    team_id: str,
    member_id: str,
    role: str,
    agent: str,
    agent_name: str,
    model: str,
    effort: str,
    read_only: bool,
    cwd: str,
    worktree_path: str,
    branch: str,
    prompt: str,
    reason: str,
    now: float | None = None,
    timeout: float = APPROVAL_TIMEOUT,
) -> ApprovalRequest:
    at = time.time() if now is None else now
    rid = secrets.token_hex(16)
    fp = request_fingerprint(
        team_id=team_id,
        role=role,
        agent=agent,
        model=model,
        effort=effort,
        read_only=read_only,
        cwd=cwd,
        worktree_path=worktree_path,
        branch=branch,
        prompt=prompt,
    )
    req = ApprovalRequest(
        request_id=rid,
        team_id=team_id,
        member_id=member_id,
        role=role,
        agent=agent,
        agent_name=agent_name,
        model=model,
        effort=effort,
        read_only=read_only,
        cwd=cwd,
        worktree_path=worktree_path,
        branch=branch,
        prompt=prompt,
        reason=reason,
        fingerprint=fp,
        created_at=at,
        expires_at=at + max(timeout, 1.0),
    )
    path = approval_path(team_id, rid)
    with lock_file(state_path(team_id)):
        _write_private_json(path, req.to_dict())
    return req


def load_approval(team_id: str, request_id: str) -> ApprovalRequest | None:
    if not (TEAM_ID.fullmatch(team_id) and TEAM_ID.fullmatch(request_id)):
        return None
    return ApprovalRequest.from_dict(read_json(approval_path(team_id, request_id)))


def pending_approvals(*, now: float | None = None) -> list[ApprovalRequest]:
    """All unexpired pending approval requests across active teams, oldest first."""
    at = time.time() if now is None else now
    root = teams_root()
    if not root.is_dir():
        return []
    found: list[ApprovalRequest] = []
    try:
        entries = list(root.iterdir())
    except OSError:
        return []
    for entry in entries:
        if not entry.is_dir() or not TEAM_ID.fullmatch(entry.name):
            continue
        approvals_dir = entry / "approvals"
        if not approvals_dir.is_dir():
            continue
        try:
            files = list(approvals_dir.glob("*.json"))
        except OSError:
            continue
        for file in files:
            req = ApprovalRequest.from_dict(read_json(file))
            if req is not None and req.status == "pending" and req.expires_at > at:
                found.append(req)
    found.sort(key=lambda r: (r.created_at, r.request_id))
    return found


def decide_approval(
    team_id: str,
    request_id: str,
    *,
    decision: str,
    consumer_id: str,
    now: float | None = None,
) -> tuple[ApprovalRequest | None, str]:
    """Consume a pending approval request atomically. Only one dashboard can decide it."""
    if decision not in ("approved", "denied", "expired"):
        return None, f"invalid decision: {decision!r}"
    at = time.time() if now is None else now
    path = approval_path(team_id, request_id)
    with lock_file(state_path(team_id)):
        req = load_approval(team_id, request_id)
        if req is None:
            return None, "approval request not found"
        if req.status != "pending":
            return None, f"approval request already {req.status}"
        if at >= req.expires_at and decision == "approved":
            req.status = "expired"
            req.decided_at = at
            _write_private_json(path, req.to_dict())
            return None, "approval request expired"
        req.status = decision
        req.decided_by = consumer_id
        req.decided_at = at
        _write_private_json(path, req.to_dict())
        return req, ""


def verify_approval(
    req: ApprovalRequest,
    expected_fingerprint: str,
    *,
    now: float,
    dashboard_attached: bool,
    lead_alive: bool,
) -> str:
    """Return '' if `req` authorises this exact launch now, else why it cannot."""
    if req.status != "approved":
        return f"approval request is {req.status}, not approved"
    if now >= req.expires_at:
        return "approval request expired"
    if not dashboard_attached:
        return "approving dashboard is no longer attached"
    if not lead_alive:
        return "Lead session is no longer running"
    if req.fingerprint != expected_fingerprint:
        return "launch details changed after approval; a fresh approval is required"
    return ""


# ── Eligibility, routing, and policy enforcement ─────────────────────────────


@dataclass(frozen=True)
class DelegationPlan:
    ok: bool
    role: str
    effective_read_only: bool = False
    needs_approval: bool = False
    candidate: route.RouteCandidate | None = None
    worktree: worktrees.Worktree | None = None
    cwd: str = ""
    strategy: str = ""
    exclusions: tuple[str, ...] = ()
    error_code: str = ""
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "ok": self.ok,
            "role": self.role,
            "read_only": self.effective_read_only,
            "needs_approval": self.needs_approval,
            "strategy": self.strategy or None,
            "cwd": self.cwd or None,
            "worktree": {
                "path": str(self.worktree.path),
                "branch": self.worktree.branch,
                "commit": self.worktree.commit,
            }
            if self.worktree
            else None,
            "selected": self.candidate.to_dict() if self.candidate else None,
            "exclusions": list(self.exclusions),
            "error": self.error_code or None,
            "reason": self.reason,
        }


def _high_usage_exclusions(
    snap: Snapshot,
    high_usage: float,
    now: float,
) -> tuple[set[str], list[str]]:
    """Exclude providers whose fresh active usage window is at or above `high_usage`."""
    blocked: set[str] = set()
    notes: list[str] = []
    for lim in snap.limits:
        if not learning.fresh(lim, now):
            continue
        windows = [
            w for w in (lim.alert_windows or lim.windows) if not w.resets_at or w.resets_at > now
        ]
        over = [w for w in windows if w.used_percent >= high_usage]
        if over:
            worst = max(over, key=lambda w: w.used_percent)
            blocked.add(lim.agent)
            notes.append(
                f"{lim.agent_name} excluded: {worst.label} at {worst.used_percent:.0f}% "
                f"(limit {high_usage:.0f}%)"
            )
    return blocked, notes


def _agent_label(agents: Sequence[Agent], agent_id: str) -> str:
    return next((a.name for a in agents if a.id == agent_id), agent_id)


def _teammate_command(candidate: route.RouteCandidate, *, read_only: bool) -> route.RouteCandidate:
    """Block Claude's interactive ExitPlanMode prompt on read-only delegated teammates."""
    if not (read_only and candidate.agent == "claude"):
        return candidate
    cmd = list(candidate.command)
    if any(arg.startswith("--disallowedTools") or arg == "--disallowed-tools" for arg in cmd):
        return candidate
    flag = "--disallowedTools=ExitPlanMode"
    if "--" in cmd:
        idx = cmd.index("--")
        cmd.insert(idx, flag)
    else:
        cmd.append(flag)
    return replace(candidate, command=tuple(cmd))


def _finalize_plan(
    *,
    role: str,
    effective_read_only: bool,
    needs_approval: bool,
    candidate: route.RouteCandidate,
    worktree: worktrees.Worktree | None,
    cwd: str,
    strategy: str,
    exclusions: tuple[str, ...],
    reason: str,
    tmux: Tmux,
    approval_ui_ready: bool,
) -> DelegationPlan:
    candidate = _teammate_command(candidate, read_only=effective_read_only)
    if needs_approval and not tmux.has_attached_dashboard():
        return DelegationPlan(
            False,
            role,
            effective_read_only=effective_read_only,
            needs_approval=True,
            candidate=candidate,
            worktree=worktree,
            cwd=cwd,
            strategy=strategy,
            exclusions=exclusions,
            error_code="dashboard_required",
            reason=(
                "this launch requires approval in an attached caseback dashboard "
                "(run caseback in tmux and attach to it)"
            ),
        )
    if needs_approval and not approval_ui_ready:
        return DelegationPlan(
            False,
            role,
            effective_read_only=effective_read_only,
            needs_approval=True,
            candidate=candidate,
            worktree=worktree,
            cwd=cwd,
            strategy=strategy,
            exclusions=exclusions,
            error_code="approval_ui_unavailable",
            reason="interactive approval UI is not available yet; failing closed",
        )
    return DelegationPlan(
        True,
        role,
        effective_read_only=effective_read_only,
        needs_approval=needs_approval,
        candidate=candidate,
        worktree=worktree,
        cwd=cwd,
        strategy=strategy,
        exclusions=exclusions,
        reason=reason,
    )


def _delegation_precheck(
    prompt: str, role: str, cfg: config.RoutingConfig
) -> tuple[str, config.RoleConfig | None, DelegationPlan | None]:
    if not cfg.teams.enabled:
        return (
            "",
            None,
            DelegationPlan(
                False,
                role,
                error_code="teams_disabled",
                reason=f"teams are off until {config.config_path()} has [teams] enabled = true",
            ),
        )
    cleaned = clean_prompt(prompt)
    if not cleaned:
        return (
            "",
            None,
            DelegationPlan(False, role, error_code="empty_prompt", reason="prompt is empty"),
        )
    if prompt_too_large(cleaned):
        return (
            "",
            None,
            DelegationPlan(
                False, role, error_code="prompt_too_large", reason="prompt is too large"
            ),
        )
    role_cfg = cfg.roles.get(role)
    if role_cfg is None:
        return (
            "",
            None,
            DelegationPlan(
                False,
                role,
                error_code="unknown_role",
                reason=f"unknown role {role!r} (roles: {', '.join(cfg.role_names())})",
            ),
        )
    return cleaned, role_cfg, None


def plan_delegation(
    team: TeamRecord,
    agents: Sequence[Agent],
    snap: Snapshot,
    prompt: str,
    *,
    role: str,
    cfg: config.RoutingConfig,
    tmux: Tmux,
    strategy: str = "",
    worktree: bool = False,
    read_only: bool | None = None,
    prefer_agent: str = "",
    prefer_model: str = "",
    now: float | None = None,
    which: route.Which | None = None,
    plan_worktree: WorktreePlanner = worktrees.plan,
    approval_ui_ready: bool = False,
) -> DelegationPlan:
    """Validate eligibility, project rules, usage thresholds, worktree, and approval policy."""
    at = snap.taken_at if now is None else now
    cleaned, role_cfg, err_plan = _delegation_precheck(prompt, role, cfg)
    if err_plan is not None or role_cfg is None:
        assert err_plan is not None
        return err_plan

    # Preserve stricter read-only constraints inherited from the Lead.
    effective_read_only = team.read_only or (
        role_cfg.read_only if read_only is None else (read_only or role_cfg.read_only)
    )
    needs_approval = (
        cfg.teams.approve_read_only if effective_read_only else cfg.teams.approve_writes
    )

    base_cwd = team.lead.cwd or team.project_cwd
    # Require a usable Git checkout before approval or launch when a worktree is required.
    needs_worktree = (not effective_read_only) and (worktree or cfg.teams.require_worktrees)
    tree: worktrees.Worktree | None = None
    if needs_worktree:
        try:
            if plan_worktree is worktrees.plan and cfg.teams.worktree_root:
                tree = worktrees.plan(base_cwd, root_dir=cfg.teams.worktree_root)
            else:
                tree = plan_worktree(base_cwd)
        except worktrees.WorktreeError as exc:
            return DelegationPlan(
                False,
                role,
                effective_read_only=effective_read_only,
                needs_approval=needs_approval,
                error_code="worktree_required",
                reason=(
                    f"write delegation requires a committed Git checkout for a worktree ({exc}); "
                    "read-only exploration, review and planning remain available"
                ),
            )

    project = cfg.project(team.project_cwd)
    exclusions: list[str] = []
    excluded: set[str] = set()
    if cfg.teams.cross_provider and team.lead.agent:
        lead_name = _agent_label(agents, team.lead.agent)
        blocked_reason = ""
        if project.allow is not None and set(project.allow) == {team.lead.agent}:
            blocked_reason = (
                f"this project permits only {lead_name}, and cross-provider delegation "
                "needs another provider"
            )
        elif prefer_agent == team.lead.agent:
            blocked_reason = f"{lead_name} is the Lead provider and cross_provider = true"
        if blocked_reason:
            return DelegationPlan(
                False,
                role,
                effective_read_only=effective_read_only,
                needs_approval=needs_approval,
                worktree=tree,
                error_code="cross_provider_blocked",
                reason=blocked_reason,
            )
        excluded.add(team.lead.agent)
        exclusions.append(f"{lead_name} excluded: Lead provider (cross_provider = true)")

    high_blocked, high_notes = _high_usage_exclusions(snap, cfg.high_usage_percent, at)
    excluded.update(high_blocked)
    exclusions.extend(high_notes)

    target_cwd = str(tree.cwd) if tree else base_cwd
    decision = route.route(
        agents,
        snap,
        cwd=target_cwd,
        source=team.project_cwd,
        role=role,
        strategy=strategy or team.strategy,
        config=cfg,
        history=learning.history(cfg.learn, at),
        exclude_agents=excluded,
        prefer_agent=prefer_agent,
        prefer_model=prefer_model,
        read_only=effective_read_only,
        prompt=cleaned,
        now=at,
        which=which,
    )
    if decision.selected is None:
        detail = "; ".join(exclusions) if exclusions else decision.reason
        if exclusions and decision.reason not in detail:
            detail = f"{decision.reason} ({'; '.join(exclusions)})"
        return DelegationPlan(
            False,
            role,
            effective_read_only=effective_read_only,
            needs_approval=needs_approval,
            worktree=tree,
            cwd=target_cwd,
            strategy=decision.strategy,
            exclusions=tuple(exclusions),
            error_code="no_eligible_provider",
            reason=detail,
        )
    return _finalize_plan(
        role=role,
        effective_read_only=effective_read_only,
        needs_approval=needs_approval,
        candidate=decision.selected,
        worktree=tree,
        cwd=target_cwd,
        strategy=decision.strategy,
        exclusions=tuple(exclusions),
        reason=decision.reason,
        tmux=tmux,
        approval_ui_ready=approval_ui_ready,
    )


def _git_common_dir(folder: str) -> Path | None:
    try:
        res = subprocess.run(
            ["git", "-C", folder, "rev-parse", "--path-format=absolute", "--git-common-dir"],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if res.returncode != 0:
        return None
    raw = res.stdout.strip()
    if not raw:
        return None
    try:
        return Path(raw).resolve()
    except OSError:
        return None


def _verify_team_checkout(team: TeamRecord, member: MemberRecord) -> tuple[str, str]:
    """Verify `member`'s checkout exists and still belongs to `team` (fail closed)."""
    if member.worktree_path:
        wt = Path(member.worktree_path)
        if wt.is_symlink() or not wt.is_dir():
            return "", f"checkout for {member.member_id} no longer exists: {member.worktree_path}"
        repo_common = _git_common_dir(team.project_cwd)
        wt_common = _git_common_dir(member.worktree_path)
        if repo_common is None or wt_common is None or wt_common != repo_common:
            return "", (
                f"checkout {member.worktree_path} cannot be verified as belonging to team "
                f"repository {team.project_cwd}"
            )
        return str(wt.resolve()), ""
    checkout = team.lead.cwd or team.project_cwd
    if not checkout or not Path(checkout).is_dir():
        return "", f"team checkout no longer exists: {checkout}"
    return checkout, ""


def _review_handback_brief(
    team: TeamRecord,
    member: MemberRecord,
    prompt: str,
    *,
    diff_reader: DiffReader,
) -> str:
    """Enrich a review prompt with branch, base commit, and diff summary without mutating git."""
    checkout = member.worktree_path or team.lead.cwd or team.project_cwd
    base = member.base_commit or "HEAD"
    changes = diff_reader(checkout, base) if checkout else None
    header = [
        f"Independent read-only review of {member.member_id} ({member.role}, {member.agent}).",
    ]
    if member.branch or member.base_commit:
        parts = [
            f"branch {member.branch}" if member.branch else "",
            f"base {member.base_commit[:12]}" if member.base_commit else "",
        ]
        header.append("Checkout: " + ", ".join(p for p in parts if p) + ".")
    if changes is not None and (changes.files or changes.new):
        edited = [f"{path} (+{a}/-{r})" for path, (a, r) in sorted(changes.files.items())[:25]]
        if len(changes.files) > 25:
            edited.append(f"... +{len(changes.files) - 25} more")
        if edited:
            header.append(
                f"Changed vs {base[:12]} (+{changes.added}/-{changes.removed}): "
                + ", ".join(edited)
            )
        if changes.new:
            shown_new = list(changes.new[:15])
            if len(changes.new) > 15:
                shown_new.append(f"... +{len(changes.new) - 15} more")
            header.append("Untracked files: " + ", ".join(shown_new))
    header.append("Stay read-only: report findings only; never merge, commit, or remove worktrees.")
    cleaned = clean_prompt(prompt)
    if cleaned:
        header.append(cleaned)
    return " ".join(header)


def plan_review(
    team: TeamRecord,
    member_id: str,
    agents: Sequence[Agent],
    snap: Snapshot,
    *,
    cfg: config.RoutingConfig,
    tmux: Tmux,
    prompt: str = "Review the changes in this checkout for bugs, edge cases and regressions.",
    strategy: str = "",
    now: float | None = None,
    which: route.Which | None = None,
    approval_ui_ready: bool = False,
) -> DelegationPlan:
    """Plan an independent read-only review of `member_id`'s exact checkout."""
    at = snap.taken_at if now is None else now
    if not cfg.teams.enabled:
        return DelegationPlan(
            False,
            "review",
            effective_read_only=True,
            error_code="teams_disabled",
            reason=f"teams are off until {config.config_path()} has [teams] enabled = true",
        )
    member = team.member(member_id)
    if member is None:
        return DelegationPlan(
            False,
            "review",
            effective_read_only=True,
            error_code="unknown_member",
            reason=f"unknown team member {member_id!r}",
        )
    checkout, checkout_err = _verify_team_checkout(team, member)
    if not checkout:
        return DelegationPlan(
            False,
            "review",
            effective_read_only=True,
            error_code="missing_checkout",
            reason=checkout_err,
        )

    excluded: set[str] = set()
    exclusions: list[str] = []
    if member.agent and AGENT_ID.fullmatch(member.agent):
        author_name = _agent_label(agents, member.agent)
        excluded.add(member.agent)
        exclusions.append(f"{author_name} excluded: authoring provider of {member_id}")
    if cfg.teams.cross_provider and team.lead.agent and team.lead.agent not in excluded:
        lead_name = _agent_label(agents, team.lead.agent)
        excluded.add(team.lead.agent)
        exclusions.append(f"{lead_name} excluded: Lead provider (cross_provider = true)")

    high_blocked, high_notes = _high_usage_exclusions(snap, cfg.high_usage_percent, at)
    excluded.update(high_blocked)
    exclusions.extend(high_notes)

    decision = route.route(
        agents,
        snap,
        cwd=checkout,
        source=team.project_cwd,
        role="review",
        strategy=strategy or team.strategy,
        config=cfg,
        history=learning.history(cfg.learn, at),
        exclude_agents=excluded,
        read_only=True,
        prompt=clean_prompt(prompt),
        now=at,
        which=which,
    )
    if decision.selected is None:
        reason = "no eligible independent reviewer: " + "; ".join(exclusions or [decision.reason])
        return DelegationPlan(
            False,
            "review",
            effective_read_only=True,
            needs_approval=cfg.teams.approve_read_only,
            cwd=checkout,
            strategy=decision.strategy,
            exclusions=tuple(exclusions),
            error_code="no_independent_reviewer",
            reason=reason,
        )
    return _finalize_plan(
        role="review",
        effective_read_only=True,
        needs_approval=cfg.teams.approve_read_only,
        candidate=decision.selected,
        worktree=None,
        cwd=checkout,
        strategy=decision.strategy,
        exclusions=tuple(exclusions),
        reason=decision.reason,
        tmux=tmux,
        approval_ui_ready=approval_ui_ready,
    )


# ── Phase 2: Async launch, status, and verified result collection ────────────


def activate_member(
    team_id: str,
    member_id: str,
    *,
    pane: str,
    tty: str,
    root_pid: int,
    started_at: float,
    prompt_marker: str,
    worktree_path: str = "",
    branch: str = "",
    base_commit: str = "",
) -> MemberRecord | None:
    """Record live pane details after tmux launch, releasing the reservation TTL."""
    path = state_path(team_id)
    if not path.exists():
        return None
    with lock_file(path):
        team = load_team(team_id)
        if team is None:
            return None
        member = team.member(member_id)
        if member is None:
            return None
        member.status = "running"
        member.pane = pane
        member.tty = tty
        member.root_pid = root_pid
        member.started_at = started_at
        member.prompt_marker = prompt_marker
        member.worktree_path = worktree_path
        member.branch = branch
        member.base_commit = base_commit
        member.expires_at = 0.0
        _write_private_json(path, team.to_dict())
        return member


def _persist_member(team_id: str, updated: MemberRecord) -> None:
    path = state_path(team_id)
    if not path.exists():
        return
    with lock_file(path):
        team = load_team(team_id)
        if team is None:
            return
        stored = team.member(updated.member_id)
        if stored is None:
            return
        if updated.session_key and not stored.session_key:
            stored.session_key = updated.session_key
        if updated.turn_prompt_at and not stored.turn_prompt_at:
            stored.turn_prompt_at = updated.turn_prompt_at
        if updated.final_reply and not stored.final_reply:
            stored.final_reply = updated.final_reply
            stored.final_reply_at = updated.final_reply_at
        if updated.status in ("done", "failed", "cancelled") and stored.status not in (
            "done",
            "failed",
            "cancelled",
        ):
            stored.status = updated.status
            stored.provider_error = updated.provider_error
        if updated.error and not stored.error:
            stored.error = updated.error
        _write_private_json(path, team.to_dict())


@dataclass(frozen=True)
class DelegateResult:
    ok: bool
    status: str  # "launched", "dry_run", "failed"
    exit_code: int
    team_id: str = ""
    member_id: str = ""
    role: str = ""
    agent: str = ""
    agent_name: str = ""
    model: str = ""
    effort: str = ""
    read_only: bool = False
    pane_id: str = ""
    cwd: str = ""
    worktree: worktrees.Worktree | None = None
    command: tuple[str, ...] = ()
    error_code: str = ""
    reason: str = ""
    exclusions: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "ok": self.ok,
            "status": self.status,
            "team_id": self.team_id or None,
            "member_id": self.member_id or None,
            "role": self.role or None,
            "agent": self.agent or None,
            "agent_name": self.agent_name or None,
            "model": self.model or None,
            "effort": self.effort or None,
            "read_only": self.read_only,
            "pane_id": self.pane_id or None,
            "cwd": self.cwd or None,
            "worktree": {
                "path": str(self.worktree.path),
                "branch": self.worktree.branch,
                "commit": self.worktree.commit,
            }
            if self.worktree
            else None,
            "command": list(self.command),
            "exclusions": list(self.exclusions),
            "error": self.error_code or None,
            "reason": self.reason,
        }


def _plan_failure(team_id: str, plan: DelegationPlan) -> DelegateResult:
    return DelegateResult(
        False,
        "failed",
        1,
        team_id=team_id,
        role=plan.role,
        agent=plan.candidate.agent if plan.candidate else "",
        agent_name=plan.candidate.agent_name if plan.candidate else "",
        model=plan.candidate.model if plan.candidate else "",
        effort=plan.candidate.effort if plan.candidate else "",
        read_only=plan.effective_read_only,
        cwd=plan.cwd,
        worktree=plan.worktree,
        error_code=plan.error_code or "delegation_failed",
        reason=plan.reason,
        exclusions=plan.exclusions,
    )


def _tagged_command(
    agents: Sequence[Agent],
    snap: Snapshot,
    *,
    team: TeamRecord,
    plan: DelegationPlan,
    tagged_prompt: str,
    cfg: config.RoutingConfig,
    now: float,
    which: route.Which | None,
) -> tuple[route.RouteCandidate | None, str]:
    assert plan.candidate is not None
    decision = route.route(
        agents,
        snap,
        cwd=plan.cwd,
        source=team.project_cwd,
        role=plan.role,
        strategy=plan.strategy or team.strategy,
        config=cfg,
        history=learning.history(cfg.learn, now),
        prefer_agent=plan.candidate.agent,
        prefer_model=plan.candidate.model,
        read_only=plan.effective_read_only,
        prompt=tagged_prompt,
        now=now,
        which=which,
    )
    if decision.selected is None:
        return None, decision.reason
    return _teammate_command(decision.selected, read_only=plan.effective_read_only), ""


def _prepare_launch_line(
    team: TeamRecord,
    member: MemberRecord,
    plan: DelegationPlan,
    tagged_prompt: str,
    *,
    agents: Sequence[Agent],
    snap: Snapshot,
    cfg: config.RoutingConfig,
    now: float,
    which: route.Which | None,
) -> tuple[route.RouteCandidate | None, str, DelegateResult | None]:
    assert plan.candidate is not None
    chosen, cmd_err = _tagged_command(
        agents,
        snap,
        team=team,
        plan=plan,
        tagged_prompt=tagged_prompt,
        cfg=cfg,
        now=now,
        which=which,
    )
    if (
        chosen is not None
        and plan.needs_approval
        and (
            chosen.agent != plan.candidate.agent
            or chosen.model != plan.candidate.model
            or chosen.effort != plan.candidate.effort
            or chosen.read_only != plan.effective_read_only
        )
    ):
        release_slot(team.team_id, member.member_id, status="cancelled")
        return (
            None,
            "",
            DelegateResult(
                False,
                "failed",
                1,
                team_id=team.team_id,
                member_id=member.member_id,
                role=plan.role,
                error_code="approval_stale",
                reason=(
                    "approved provider, model, effort or permissions changed before launch; "
                    "fresh approval required"
                ),
            ),
        )
    line = (
        shell_line(list(chosen.command), pause_on_fail=True, which=which)
        if chosen is not None
        else None
    )
    if chosen is None or line is None:
        release_slot(team.team_id, member.member_id, status="failed")
        why = cmd_err or f"can't find {plan.candidate.command[0]} on PATH"
        return (
            None,
            "",
            DelegateResult(
                False,
                "failed",
                1,
                team_id=team.team_id,
                member_id=member.member_id,
                role=plan.role,
                error_code="launch_command_failed",
                reason=why,
            ),
        )
    if plan.worktree is not None:
        try:
            plan.worktree.create()
        except worktrees.WorktreeError as exc:
            release_slot(team.team_id, member.member_id, status="failed")
            return (
                None,
                "",
                DelegateResult(
                    False,
                    "failed",
                    1,
                    team_id=team.team_id,
                    member_id=member.member_id,
                    role=plan.role,
                    error_code="worktree_create_failed",
                    reason=f"cannot create worktree: {exc}",
                ),
            )
        line = plan.worktree.guard(line)
    return chosen, line, None


def _lead_still_alive(team: TeamRecord, tmux: Tmux, is_alive: AliveFn) -> bool:
    if team.lead.root_pid > 0:
        if not is_alive(team.lead.root_pid):
            return False
        if team.lead.pane:
            pane_pid = tmux.pane_pid(team.lead.pane)
            if pane_pid > 0 and pane_pid != team.lead.root_pid:
                return False
        return True
    return tmux.pane_alive(team.lead.pane) if team.lead.pane else True


def _check_approval_poll(
    team: TeamRecord,
    req: ApprovalRequest,
    *,
    tmux: Tmux,
    is_alive: AliveFn,
    deadline: float,
) -> tuple[bool, str, str]:
    """Return `(done, error_code, reason)` for one approval poll iteration."""
    current = load_approval(team.team_id, req.request_id)
    if current is None:
        return True, "approval_missing", "approval request disappeared before launch"
    if current.status in ("denied", "expired"):
        code = "approval_denied" if current.status == "denied" else "approval_timeout"
        msg = (
            "delegation denied in the dashboard"
            if code == "approval_denied"
            else "approval request expired"
        )
        return True, code, msg
    now_t = time.time()
    attached = tmux.has_attached_dashboard()
    lead_ok = _lead_still_alive(team, tmux, is_alive)
    if current.status == "approved":
        err = verify_approval(
            current, req.fingerprint, now=now_t, dashboard_attached=attached, lead_alive=lead_ok
        )
        return (True, "", "") if not err else (True, "approval_invalid", err)
    if not attached or not lead_ok or now_t >= deadline:
        decide_approval(team.team_id, req.request_id, decision="expired", consumer_id="caller")
        code, reason = (
            ("dashboard_required", "approving dashboard detached before decision")
            if not attached
            else (
                ("lead_exited", "Team Lead exited while waiting for approval")
                if not lead_ok
                else ("approval_timeout", "timed out waiting for dashboard approval")
            )
        )
        return True, code, reason
    return False, "", ""


def _await_approval(
    team: TeamRecord,
    member: MemberRecord,
    plan: DelegationPlan,
    prompt: str,
    *,
    tmux: Tmux,
    timeout: float,
    interval: float,
    is_alive: AliveFn,
    on_status: StatusCallback | None,
) -> tuple[str, str]:
    """Write a bound approval request and wait without holding locks until decided or expired."""
    assert plan.candidate is not None
    selected = plan.candidate
    wt_path = str(plan.worktree.path) if plan.worktree else ""
    wt_branch = plan.worktree.branch if plan.worktree else ""
    req = create_approval(
        team_id=team.team_id,
        member_id=member.member_id,
        role=plan.role,
        agent=selected.agent,
        agent_name=selected.agent_name,
        model=selected.model,
        effort=selected.effort,
        read_only=plan.effective_read_only,
        cwd=plan.cwd,
        worktree_path=wt_path,
        branch=wt_branch,
        prompt=clean_prompt(prompt),
        reason=plan.reason,
        timeout=timeout,
    )
    if on_status is not None:
        on_status(
            f"waiting for dashboard approval for {member.member_id} "
            f"({selected.agent_name}, press A in caseback)"
        )
    deadline = time.time() + max(timeout, 0.05)
    step = max(interval, 0.02)
    while True:
        done, code, reason = _check_approval_poll(
            team, req, tmux=tmux, is_alive=is_alive, deadline=deadline
        )
        if done:
            return code, reason
        time.sleep(min(step, max(0.01, deadline - time.time())))


def _launch_pane(
    team: TeamRecord,
    member: MemberRecord,
    plan: DelegationPlan,
    chosen: route.RouteCandidate,
    line: str,
    *,
    marker: str,
    cfg: config.RoutingConfig,
    tmux: Tmux,
    review_target: MemberRecord | None,
) -> DelegateResult:
    tree = plan.worktree
    launch_rec = (
        learning.Launch(
            learning.project_id(team.project_cwd),
            plan.role,
            chosen.agent,
            chosen.model,
            chosen.effort,
            "auto",
            team=team.team_id,
        )
        if cfg.learn
        else None
    )
    launched_at = time.time()
    pane = tmux.start_hidden_pane(
        Start(
            line,
            plan.cwd,
            chosen.env,
            parent=team.lead.session_key,
            role=plan.role,
            team=team.team_id,
            launch=launch_rec,
        ),
        near=team.lead.pane,
    )
    if pane is None:
        release_slot(team.team_id, member.member_id, status="failed")
        why = "couldn't start teammate pane in tmux"
        if tree is not None:
            why += f" (kept worktree {tree.description})"
        return DelegateResult(
            False,
            "failed",
            1,
            team_id=team.team_id,
            member_id=member.member_id,
            role=plan.role,
            worktree=tree,
            error_code="tmux_launch_failed",
            reason=why,
        )
    # A reviewer shares the target's checkout. Only new worktrees go through create().
    if review_target is not None:
        path = review_target.worktree_path
        branch = review_target.branch
        base = review_target.base_commit
    else:
        path = str(tree.path) if tree else ""
        branch = tree.branch if tree else ""
        base = tree.commit if tree else ""
    activate_member(
        team.team_id,
        member.member_id,
        pane=pane.id,
        tty=pane.tty,
        root_pid=pane.pid,
        started_at=launched_at,
        prompt_marker=marker,
        worktree_path=path,
        branch=branch,
        base_commit=base,
    )
    return DelegateResult(
        True,
        "launched",
        0,
        team_id=team.team_id,
        member_id=member.member_id,
        role=plan.role,
        agent=chosen.agent,
        agent_name=chosen.agent_name,
        model=chosen.model,
        effort=chosen.effort,
        read_only=plan.effective_read_only,
        pane_id=pane.id,
        cwd=plan.cwd,
        worktree=tree,
        command=chosen.command,
        reason=plan.reason,
        exclusions=plan.exclusions,
    )


LoadConfig = Callable[[], config.RoutingConfig]


def _revalidate_approved_eligibility(
    fresh_team: TeamRecord,
    plan: DelegationPlan,
    fresh_snap: Snapshot,
    fresh_cfg: config.RoutingConfig,
    *,
    fresh_now: float,
    tmux: Tmux,
    is_alive: AliveFn,
) -> tuple[str, str]:
    """Recheck config, ownership, capacity, usage, and policy immediately before launch."""
    assert plan.candidate is not None
    selected = plan.candidate
    role_cfg = fresh_cfg.roles.get(plan.role)
    high_blocked, high_notes = _high_usage_exclusions(
        fresh_snap, fresh_cfg.high_usage_percent, fresh_now
    )
    high_detail = next((n for n in high_notes if selected.agent_name in n), "high usage threshold")
    checks: tuple[tuple[bool, str, str], ...] = (
        (
            not fresh_cfg.teams.enabled,
            "teams_disabled",
            "teams were disabled before launch; fresh approval required",
        ),
        (
            not _lead_still_alive(fresh_team, tmux, is_alive),
            "lead_exited",
            "Team Lead exited before launch",
        ),
        (
            active_slots(fresh_team, fresh_snap, tmux, now=fresh_now, is_alive=is_alive)
            > fresh_cfg.teams.max_agents,
            "capacity_reached",
            "team capacity changed before launch; slot cap exceeded",
        ),
        (
            not fresh_cfg.project(fresh_team.project_cwd).allows(selected.agent),
            "approval_stale",
            f"project configuration now disallows {selected.agent_name}; fresh approval required",
        ),
        (
            fresh_cfg.teams.cross_provider and selected.agent == fresh_team.lead.agent,
            "approval_stale",
            f"{selected.agent_name} is now blocked by cross_provider policy; "
            "fresh approval required",
        ),
        (role_cfg is None, "approval_stale", f"role {plan.role!r} is no longer configured"),
        (
            role_cfg is not None
            and (fresh_team.read_only or role_cfg.read_only)
            and not plan.effective_read_only,
            "approval_stale",
            f"role {plan.role!r} now requires read-only mode; fresh approval required",
        ),
        (
            not plan.effective_read_only
            and fresh_cfg.teams.require_worktrees
            and plan.worktree is None,
            "approval_stale",
            "worktrees are now required for write delegations; fresh approval required",
        ),
        (
            selected.agent in high_blocked,
            "approval_stale",
            f"provider became ineligible during approval wait: {high_detail}",
        ),
    )
    for bad, code, reason in checks:
        if bad:
            return code, reason
    return "", ""


def _dry_run_result(
    team: TeamRecord,
    plan: DelegationPlan,
    selected: route.RouteCandidate,
    *,
    snap: Snapshot,
    cfg: config.RoutingConfig,
    tmux: Tmux,
    now: float,
    is_alive: AliveFn,
) -> DelegateResult:
    used = active_slots(team, snap, tmux, now=now, is_alive=is_alive)
    if used >= cfg.teams.max_agents:
        retirable = retirable_members(team, snap, tmux, now=now, is_alive=is_alive)
        hint = (
            f" (retire completed teammates with: caseback team retire {retirable[0]})"
            if retirable
            else ""
        )
        return DelegateResult(
            False,
            "failed",
            1,
            team_id=team.team_id,
            role=plan.role,
            agent=selected.agent,
            agent_name=selected.agent_name,
            model=selected.model,
            effort=selected.effort,
            read_only=plan.effective_read_only,
            cwd=plan.cwd,
            worktree=plan.worktree,
            command=selected.command,
            exclusions=plan.exclusions,
            error_code="capacity_reached",
            reason=f"team at capacity ({used}/{cfg.teams.max_agents} slots){hint}",
        )
    return DelegateResult(
        True,
        "dry_run",
        0,
        team_id=team.team_id,
        role=plan.role,
        agent=selected.agent,
        agent_name=selected.agent_name,
        model=selected.model,
        effort=selected.effort,
        read_only=plan.effective_read_only,
        cwd=plan.cwd,
        worktree=plan.worktree,
        command=selected.command,
        reason=plan.reason,
        exclusions=plan.exclusions,
    )


def _launch_planned(
    team: TeamRecord,
    plan: DelegationPlan,
    prompt: str,
    *,
    agents: Sequence[Agent],
    snap: Snapshot,
    cfg: config.RoutingConfig,
    tmux: Tmux,
    dry_run: bool,
    now: float,
    which: route.Which | None,
    is_alive: AliveFn,
    approval_timeout: float = APPROVAL_TIMEOUT,
    approval_interval: float = 0.25,
    on_status: StatusCallback | None = None,
    load_snap: LoadSnapshot | None = None,
    load_cfg: LoadConfig | None = None,
    review_target: MemberRecord | None = None,
    on_reserved: Callable[[str], None] | None = None,
) -> DelegateResult:
    # Both delegate and review must be able to tag the child with a stable parent.
    parent = team.lead.session_key
    if plan.ok and (
        not SESSION_KEY.fullmatch(parent) or not parent.startswith(f"{team.lead.agent}:")
    ):
        plan = replace(
            plan,
            ok=False,
            error_code="lead_not_ready",
            reason="Retry when the Lead's permanent session ID appears in caseback team status.",
        )
    if not plan.ok or plan.candidate is None:
        return _plan_failure(team.team_id, plan)
    selected = plan.candidate
    if dry_run:
        return _dry_run_result(
            team,
            plan,
            selected,
            snap=snap,
            cfg=cfg,
            tmux=tmux,
            now=now,
            is_alive=is_alive,
        )

    reserve_ttl = (
        max(RESERVATION_TTL, approval_timeout + 30.0) if plan.needs_approval else RESERVATION_TTL
    )
    member, reserve_err = reserve_slot(
        team.team_id,
        role=plan.role,
        agent=selected.agent,
        model=selected.model,
        effort=selected.effort,
        read_only=plan.effective_read_only,
        max_agents=cfg.teams.max_agents,
        snap=snap,
        tmux=tmux,
        now=now,
        ttl=reserve_ttl,
        is_alive=is_alive,
    )
    if member is None:
        return DelegateResult(
            False,
            "failed",
            1,
            team_id=team.team_id,
            role=plan.role,
            error_code="capacity_reached",
            reason=reserve_err,
        )

    if on_reserved is not None:
        try:
            on_reserved(member.member_id)
        except (Exception, KeyboardInterrupt):
            release_slot(team.team_id, member.member_id)
            raise

    if plan.needs_approval:
        err_code, err_reason = _await_approval(
            team,
            member,
            plan,
            prompt,
            tmux=tmux,
            timeout=approval_timeout,
            interval=approval_interval,
            is_alive=is_alive,
            on_status=on_status,
        )
        if not err_code:
            fresh_now = time.time() if (load_snap is not None or load_cfg is not None) else now
            fresh_cfg = load_cfg() if load_cfg is not None else cfg
            fresh_snap = load_snap(fresh_now) if load_snap is not None else snap
            if load_snap is not None:
                tmux.refresh(fresh_snap.sessions)
            fresh_team = load_team(team.team_id)
            if fresh_team is None:
                err_code, err_reason = "unknown_team", "team record disappeared before launch"
            elif fresh_team.lead.session_key != parent:
                err_code, err_reason = "session_mismatch", "Lead session changed during approval"
            else:
                err_code, err_reason = _revalidate_approved_eligibility(
                    fresh_team,
                    plan,
                    fresh_snap,
                    fresh_cfg,
                    fresh_now=fresh_now,
                    tmux=tmux,
                    is_alive=is_alive,
                )
                if not err_code:
                    team, cfg, snap, now = fresh_team, fresh_cfg, fresh_snap, fresh_now
        if err_code:
            release_slot(team.team_id, member.member_id, status="cancelled")
            return DelegateResult(
                False,
                "failed",
                1,
                team_id=team.team_id,
                member_id=member.member_id,
                role=plan.role,
                agent=selected.agent,
                agent_name=selected.agent_name,
                model=selected.model,
                effort=selected.effort,
                read_only=plan.effective_read_only,
                cwd=plan.cwd,
                worktree=plan.worktree,
                error_code=err_code,
                reason=err_reason,
                exclusions=plan.exclusions,
            )

    tag = secrets.token_hex(3)
    marker = f"[caseback team {member.member_id} {tag}]"
    tagged_prompt = f"{marker} {clean_prompt(prompt)}"
    chosen, line, prep_err = _prepare_launch_line(
        team,
        member,
        plan,
        tagged_prompt,
        agents=agents,
        snap=snap,
        cfg=cfg,
        now=now,
        which=which,
    )
    if prep_err is not None or chosen is None:
        assert prep_err is not None
        return prep_err
    return _launch_pane(
        team,
        member,
        plan,
        chosen,
        line,
        marker=marker,
        cfg=cfg,
        tmux=tmux,
        review_target=review_target,
    )


def delegate(
    team: TeamRecord,
    agents: Sequence[Agent],
    snap: Snapshot,
    prompt: str,
    *,
    role: str,
    cfg: config.RoutingConfig,
    tmux: Tmux,
    strategy: str = "",
    worktree: bool = False,
    read_only: bool | None = None,
    prefer_agent: str = "",
    prefer_model: str = "",
    dry_run: bool = False,
    now: float | None = None,
    which: route.Which | None = None,
    plan_worktree: WorktreePlanner = worktrees.plan,
    approval_ui_ready: bool = False,
    approval_timeout: float = APPROVAL_TIMEOUT,
    approval_interval: float = 0.25,
    on_status: StatusCallback | None = None,
    is_alive: AliveFn = pid_alive,
    load_snap: LoadSnapshot | None = None,
    load_cfg: LoadConfig | None = None,
    on_reserved: Callable[[str], None] | None = None,
) -> DelegateResult:
    """Plan, reserve capacity, and asynchronously launch a teammate in a hidden tmux pane."""
    at = snap.taken_at if now is None else now
    plan = plan_delegation(
        team,
        agents,
        snap,
        prompt,
        role=role,
        cfg=cfg,
        tmux=tmux,
        strategy=strategy,
        worktree=worktree,
        read_only=read_only,
        prefer_agent=prefer_agent,
        prefer_model=prefer_model,
        now=at,
        which=which,
        plan_worktree=plan_worktree,
        approval_ui_ready=approval_ui_ready,
    )
    return _launch_planned(
        team,
        plan,
        prompt,
        agents=agents,
        snap=snap,
        cfg=cfg,
        tmux=tmux,
        dry_run=dry_run,
        now=at,
        which=which,
        is_alive=is_alive,
        approval_timeout=approval_timeout,
        approval_interval=approval_interval,
        on_status=on_status,
        load_snap=load_snap,
        load_cfg=load_cfg,
        on_reserved=on_reserved,
    )


def review(
    team: TeamRecord,
    member_id: str,
    agents: Sequence[Agent],
    snap: Snapshot,
    *,
    cfg: config.RoutingConfig,
    tmux: Tmux,
    prompt: str = "Review the changes in this checkout for bugs, edge cases and regressions.",
    strategy: str = "",
    dry_run: bool = False,
    now: float | None = None,
    which: route.Which | None = None,
    approval_ui_ready: bool = False,
    approval_timeout: float = APPROVAL_TIMEOUT,
    approval_interval: float = 0.25,
    on_status: StatusCallback | None = None,
    is_alive: AliveFn = pid_alive,
    diff_reader: DiffReader | None = None,
    load_snap: LoadSnapshot | None = None,
    load_cfg: LoadConfig | None = None,
) -> DelegateResult:
    """Plan, reserve capacity, and asynchronously launch an independent read-only reviewer."""
    at = snap.taken_at if now is None else now
    target = team.member(member_id)
    reader = _default_diff if diff_reader is None else diff_reader
    enriched = (
        _review_handback_brief(team, target, prompt, diff_reader=reader)
        if target is not None
        else prompt
    )
    plan = plan_review(
        team,
        member_id,
        agents,
        snap,
        cfg=cfg,
        tmux=tmux,
        prompt=enriched,
        strategy=strategy,
        now=at,
        which=which,
        approval_ui_ready=approval_ui_ready,
    )
    return _launch_planned(
        team,
        plan,
        enriched,
        review_target=target,
        agents=agents,
        snap=snap,
        cfg=cfg,
        tmux=tmux,
        dry_run=dry_run,
        now=at,
        which=which,
        is_alive=is_alive,
        approval_timeout=approval_timeout,
        approval_interval=approval_interval,
        on_status=on_status,
        load_snap=load_snap,
        load_cfg=load_cfg,
    )


# ── Syncing member state, team status, and verified result collection ────────


def _match_member_session(
    member: MemberRecord,
    snap: Snapshot,
    tmux: Tmux,
    *,
    is_descendant: DescendsFn,
) -> tuple[Session | None, bool, bool]:
    """Return `(matched_session, pane_alive, pane_replaced)` for `member`."""
    pane_pid = tmux.pane_pid(member.pane) if member.pane else 0
    if member.root_pid > 0 and pane_pid > 0 and pane_pid != member.root_pid:
        return None, True, True
    alive_pane = (
        pane_pid == member.root_pid
        if member.root_pid > 0
        else (bool(member.pane) and tmux.pane_alive(member.pane))
    )
    live = [s for s in snap.sessions if s.alive and s.agent == member.agent and s.pid > 0]
    if not live or not member.tty or not alive_pane:
        return None, alive_pane, False
    ttys = tmux.ttys([s.pid for s in live])
    for s in live:
        if ttys.get(s.pid) != member.tty:
            continue
        if (
            member.started_at
            and s.started_at
            and s.started_at < member.started_at - LAUNCH_CLOCK_SLACK
        ):
            continue
        if member.root_pid > 0 and not is_descendant(s.pid, member.root_pid):
            continue
        if (
            member.session_key
            and s.key != member.session_key
            and not (s.session_id and member.session_key == f"{member.agent}:{s.pid}")
        ):
            continue
        return s, True, False
    return None, alive_pane, False


def _delegated_turn_finished(session: Session) -> bool:
    a = session.activity
    if a is None or a.agents_running:
        return False
    if session.status is Status.WAITING and session.waiting_for is WaitReason.PLAN:
        return bool(a.last_response)
    if (
        session.status is Status.WATCHING
        and session.agent == "claude"
        and a.response_final
        and a.last_response
        and a.last_response_at >= a.last_prompt_at
        and a.last_turn_end >= a.last_response_at
    ):
        return True
    if session.status is not Status.IDLE:
        return False
    return bool(a.last_response or a.last_error or a.turn_durations_ms)


def _evaluate_delegated_turn(member: MemberRecord, session: Session) -> str | None:
    """Return terminal state ('done'/'failed') if the delegated turn concluded, else None."""
    a = session.activity
    if a is None or a.last_prompt_at <= 0:
        return None
    if member.prompt_marker:
        matches_turn = member.prompt_marker in a.last_prompt
    else:
        if not member.turn_prompt_at:
            member.turn_prompt_at = a.last_prompt_at
        matches_turn = a.last_prompt_at == member.turn_prompt_at
    if matches_turn and not member.turn_prompt_at:
        member.turn_prompt_at = a.last_prompt_at
    if not matches_turn:
        member.status = "failed"
        member.error = "delegated turn was superseded by another prompt before completing"
        return "failed"
    if not _delegated_turn_finished(session):
        return None
    if a.last_error:
        member.status = "failed"
        member.error = a.last_error
        member.provider_error = True
        return "failed"
    if a.last_response and a.last_response_at >= a.last_prompt_at:
        member.final_reply = a.last_response
        member.final_reply_at = a.last_response_at
        member.status = "done"
        return "done"
    member.status = "failed"
    member.error = "delegated turn ended without a verified reply"
    return "failed"


def _sync_live_session(member: MemberRecord, session: Session) -> tuple[str, bool, str, str]:
    """Update `member` from its live owned `session`.

    Returns `(state, needs_input, waiting_for, waiting_on)`.
    """
    if has_permanent_session_key(session) and (
        not member.session_key or member.session_key == f"{member.agent}:{session.pid}"
    ):
        member.session_key = session.key
    a = session.activity
    waiting_for = (
        session.waiting_for.value
        if session.status is Status.WAITING and session.waiting_for
        else ("input" if session.status is Status.WAITING else "")
    )
    needs_input = session.status is Status.WAITING and session.waiting_for is not WaitReason.PLAN
    waiting_on = a.waiting_on if (needs_input and a is not None) else ""

    if member.status == "done":
        if session.waiting_for is WaitReason.PLAN:
            return "done", False, "", ""
        return "done", needs_input, waiting_for, waiting_on
    if member.status in ("failed", "cancelled"):
        return member.status, False, "", ""
    if terminal := _evaluate_delegated_turn(member, session):
        return terminal, False, "", ""
    if session.status is Status.NEW:
        return "starting", False, "", ""
    return ("waiting", True, waiting_for, waiting_on) if needs_input else ("busy", False, "", "")


@dataclass(frozen=True)
class MemberSnapshot:
    member_id: str
    role: str
    agent: str
    model: str
    effort: str
    read_only: bool
    state: str  # starting, busy, waiting, idle, done, failed, cancelled, missing
    session_key: str = ""
    pane_id: str = ""
    needs_input: bool = False
    waiting_for: str = ""
    waiting_on: str = ""
    worktree_path: str = ""
    branch: str = ""
    output_tokens: int = 0
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "member_id": self.member_id,
            "role": self.role,
            "agent": self.agent,
            "model": self.model or None,
            "effort": self.effort or None,
            "read_only": self.read_only,
            "state": self.state,
            "session_key": self.session_key or None,
            "pane_id": self.pane_id or None,
            "needs_input": self.needs_input,
            "waiting_for": self.waiting_for or None,
            "waiting_on": self.waiting_on or None,
            "worktree_path": self.worktree_path or None,
            "branch": self.branch or None,
            "output_tokens": self.output_tokens,
            "error": self.error or None,
        }


def sync_member(
    team: TeamRecord,
    member: MemberRecord,
    snap: Snapshot,
    tmux: Tmux,
    *,
    is_descendant: DescendsFn = descends_from,
) -> MemberSnapshot:
    """Observe `member` against `snap`/`tmux`, freeze any verified reply, and persist updates."""
    if member.status in ("reserved", "launching"):
        return MemberSnapshot(
            member_id=member.member_id,
            role=member.role,
            agent=member.agent,
            model=member.model,
            effort=member.effort,
            read_only=member.read_only,
            state=member.status,
            session_key=member.session_key,
            pane_id=member.pane,
            worktree_path=member.worktree_path,
            branch=member.branch,
            error=member.error,
        )

    before = (member.session_key, member.status, member.final_reply, member.error)
    matched, pane_alive, replaced = _match_member_session(
        member, snap, tmux, is_descendant=is_descendant
    )
    output_tokens = matched.activity.tokens.output if (matched and matched.activity) else 0
    needs_input = False
    waiting_for = ""
    waiting_on = ""

    if replaced:
        if member.status not in ("done", "failed", "cancelled"):
            member.status = "failed"
            member.error = "teammate pane was replaced before the delegated turn completed"
        state = member.status
    elif matched is not None:
        state, needs_input, waiting_for, waiting_on = _sync_live_session(member, matched)
    elif member.status in ("done", "failed", "cancelled"):
        state = member.status
    elif pane_alive:
        state = "starting"
    else:
        member.status = "failed"
        member.error = member.error or "teammate ended before completing the delegated turn"
        state = "failed"

    after = (member.session_key, member.status, member.final_reply, member.error)
    if after != before:
        _persist_member(team.team_id, member)

    return MemberSnapshot(
        member_id=member.member_id,
        role=member.role,
        agent=member.agent,
        model=member.model,
        effort=member.effort,
        read_only=member.read_only,
        state=state,
        session_key=member.session_key,
        pane_id=member.pane,
        needs_input=needs_input,
        waiting_for=waiting_for,
        waiting_on=waiting_on,
        worktree_path=member.worktree_path,
        branch=member.branch,
        output_tokens=output_tokens,
        error=member.error,
    )


@dataclass(frozen=True)
class TeamStatus:
    team_id: str
    project_cwd: str
    strategy: str
    lead: MemberSnapshot
    members: tuple[MemberSnapshot, ...]
    needs_input: tuple[str, ...]
    waiting_for_result: tuple[str, ...]
    notes_count: int = 0
    slots_used: int = 0
    max_agents: int = 0
    slots_available: int = 0
    retirable: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "ok": True,
            "team_id": self.team_id,
            "project_cwd": self.project_cwd,
            "strategy": self.strategy,
            "lead": self.lead.to_dict(),
            "members": [m.to_dict() for m in self.members],
            "needs_input": list(self.needs_input),
            "waiting_for_result": list(self.waiting_for_result),
            "notes_count": self.notes_count,
            "slots_used": self.slots_used,
            "max_agents": self.max_agents,
            "slots_available": self.slots_available,
            "retirable": list(self.retirable),
        }


def _lead_snapshot(team: TeamRecord, snap: Snapshot, tmux: Tmux) -> MemberSnapshot:
    lead_s = next((s for s in snap.sessions if s.alive and s.key == team.lead.session_key), None)
    if lead_s is None and team.lead.pane:
        pane_alive = tmux.pane_alive(team.lead.pane)
        state = "starting" if pane_alive else "missing"
        return MemberSnapshot(
            member_id="lead",
            role="lead",
            agent=team.lead.agent,
            model=team.lead.model,
            effort=team.lead.effort,
            read_only=team.lead.read_only,
            state=state,
            session_key=team.lead.session_key,
            pane_id=team.lead.pane,
        )
    assert lead_s is not None
    waiting_for = (
        lead_s.waiting_for.value
        if lead_s.status is Status.WAITING and lead_s.waiting_for
        else ("input" if lead_s.status is Status.WAITING else "")
    )
    needs_input = lead_s.status is Status.WAITING
    waiting_on = lead_s.activity.waiting_on if (needs_input and lead_s.activity) else ""
    tokens_out = lead_s.activity.tokens.output if lead_s.activity else 0
    return MemberSnapshot(
        member_id="lead",
        role="lead",
        agent=lead_s.agent,
        model=team.lead.model,
        effort=team.lead.effort,
        read_only=team.lead.read_only,
        state=lead_s.status.value,
        session_key=lead_s.key,
        pane_id=team.lead.pane,
        needs_input=needs_input,
        waiting_for=waiting_for,
        waiting_on=waiting_on,
        output_tokens=tokens_out,
    )


def team_status(
    team: TeamRecord,
    snap: Snapshot,
    tmux: Tmux,
    *,
    cfg: config.RoutingConfig | None = None,
    is_descendant: DescendsFn = descends_from,
    is_alive: AliveFn = pid_alive,
) -> TeamStatus:
    """Current status of the Lead and every teammate, including who needs input or is pending."""
    lead_view = _lead_snapshot(team, snap, tmux)
    views = tuple(
        sync_member(team, m, snap, tmux, is_descendant=is_descendant) for m in team.members
    )
    needs = tuple(m.member_id for m in (lead_view, *views) if m.needs_input)
    pending = tuple(
        m.member_id for m in views if m.state in ("starting", "busy", "waiting", "reserved")
    )
    used = active_slots(team, snap, tmux, now=snap.taken_at, is_alive=is_alive)
    max_agents = cfg.teams.max_agents if cfg is not None else 0
    available = max(0, max_agents - used) if max_agents > 0 else 0
    retirable = retirable_members(team, snap, tmux, now=snap.taken_at, is_alive=is_alive)
    return TeamStatus(
        team_id=team.team_id,
        project_cwd=team.project_cwd,
        strategy=team.strategy,
        lead=lead_view,
        members=views,
        needs_input=needs,
        waiting_for_result=pending,
        notes_count=len(read_notes(team.team_id)),
        slots_used=used,
        max_agents=max_agents,
        slots_available=available,
        retirable=retirable,
    )


def _default_diff(folder: str, base: str) -> gitdiff.Changes | None:
    return gitdiff.read(folder, base=base or "HEAD")


@dataclass(frozen=True)
class MemberResult:
    ok: bool
    exit_code: int
    team_id: str
    member_id: str
    role: str = ""
    agent: str = ""
    status: str = ""  # starting, busy, waiting, done, failed, cancelled, timed_out
    session_key: str = ""
    pane_id: str = ""
    needs_input: bool = False
    waiting_for: str = ""
    waiting_on: str = ""
    worktree_path: str = ""
    branch: str = ""
    base_commit: str = ""
    diff: gitdiff.Changes | None = None
    response: str = ""
    error_code: str = ""
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "ok": self.ok,
            "team_id": self.team_id,
            "member_id": self.member_id,
            "role": self.role or None,
            "agent": self.agent or None,
            "status": self.status,
            "session_key": self.session_key or None,
            "pane_id": self.pane_id or None,
            "needs_input": self.needs_input,
            "waiting_for": self.waiting_for or None,
            "waiting_on": self.waiting_on or None,
            "worktree": {
                "path": self.worktree_path,
                "branch": self.branch,
                "base_commit": self.base_commit,
            }
            if self.worktree_path
            else None,
            "diff": {
                "files": {
                    path: {"added": a, "removed": r} for path, (a, r) in self.diff.files.items()
                },
                "added": self.diff.added,
                "removed": self.diff.removed,
                "new_files": list(self.diff.new),
            }
            if self.diff is not None
            else None,
            "response": self.response,
            "error": self.error_code or None,
            "reason": self.reason,
        }


def _build_member_result(
    team: TeamRecord,
    member: MemberRecord,
    view: MemberSnapshot,
    *,
    diff_reader: DiffReader,
    timed_out: bool = False,
) -> MemberResult:
    checkout = member.worktree_path or team.lead.cwd or team.project_cwd
    changes = diff_reader(checkout, member.base_commit or "HEAD") if checkout else None
    if timed_out:
        return MemberResult(
            False,
            events.TIMED_OUT,
            team.team_id,
            member.member_id,
            role=member.role,
            agent=member.agent,
            status="timed_out",
            session_key=member.session_key,
            pane_id=member.pane,
            needs_input=view.needs_input,
            waiting_for=view.waiting_for,
            waiting_on=view.waiting_on,
            worktree_path=member.worktree_path,
            branch=member.branch,
            base_commit=member.base_commit,
            diff=changes,
            response="",
            error_code="timed_out",
            reason=f"timed out waiting for {member.member_id} (still {view.state})",
        )
    terminal_fail = view.state in ("failed", "cancelled")
    return MemberResult(
        not terminal_fail,
        1 if terminal_fail else 0,
        team.team_id,
        member.member_id,
        role=member.role,
        agent=member.agent,
        status=view.state,
        session_key=member.session_key,
        pane_id=member.pane,
        needs_input=view.needs_input,
        waiting_for=view.waiting_for,
        waiting_on=view.waiting_on,
        worktree_path=member.worktree_path,
        branch=member.branch,
        base_commit=member.base_commit,
        diff=changes,
        response=member.final_reply if view.state == "done" else "",
        error_code="member_failed" if terminal_fail else "",
        reason=member.error if terminal_fail else "",
    )


def member_result(
    team_id: str,
    member_id: str,
    *,
    load: LoadSnapshot,
    tmux: Tmux,
    wait: bool = False,
    timeout: float | None = None,
    interval: float = 1.0,
    on_status: StatusCallback | None = None,
    is_descendant: DescendsFn = descends_from,
    diff_reader: DiffReader = _default_diff,
) -> MemberResult:
    """Return `member_id`'s current state/diff/verified reply, or wait up to `timeout` seconds."""
    team = load_team(team_id)
    if team is None:
        return MemberResult(
            False, 1, team_id, member_id, status="failed", error_code="unknown_team",
            reason=f"team {team_id} not found",
        )  # fmt: skip
    member = team.member(member_id)
    if member is None:
        return MemberResult(
            False, 1, team_id, member_id, status="failed", error_code="unknown_member",
            reason=f"unknown team member {member_id!r}",
        )  # fmt: skip

    cur_team: TeamRecord = team
    cur_member: MemberRecord = member

    def poll_once(snap: Snapshot) -> MemberSnapshot:
        nonlocal cur_team, cur_member
        tmux.refresh(snap.sessions)
        fresh_team = load_team(team_id)
        if fresh_team is not None:
            fresh_member = fresh_team.member(member_id)
            if fresh_member is not None:
                cur_team, cur_member = fresh_team, fresh_member
        return sync_member(cur_team, cur_member, snap, tmux, is_descendant=is_descendant)

    if not wait:
        view = poll_once(load(time.time()))
        return _build_member_result(cur_team, cur_member, view, diff_reader=diff_reader)

    limit = DEFAULT_RESULT_TIMEOUT if timeout is None else max(timeout, 0.0)
    deadline = time.time() + limit
    told_wait = ""
    last_view: MemberSnapshot | None = None
    for snap in events.follow(load, max(interval, 0.2), deadline=deadline):
        last_view = poll_once(snap)
        if last_view.state in ("done", "failed", "cancelled"):
            return _build_member_result(cur_team, cur_member, last_view, diff_reader=diff_reader)
        if last_view.needs_input and on_status is not None and last_view.waiting_for != told_wait:
            told_wait = last_view.waiting_for
            on_status(
                f"{cur_member.member_id} is waiting on you ({told_wait}) in tmux pane "
                f"{cur_member.pane}"
            )
        if time.time() >= deadline:
            break
    if last_view is None:
        last_view = poll_once(load(time.time()))
    return _build_member_result(
        cur_team, cur_member, last_view, diff_reader=diff_reader, timed_out=True
    )


@dataclass(frozen=True)
class RetireResult:
    ok: bool
    exit_code: int
    team_id: str
    member_id: str
    status: str = ""
    slot_freed: bool = False
    worktree_path: str = ""
    branch: str = ""
    error_code: str = ""
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "ok": self.ok,
            "team_id": self.team_id,
            "member_id": self.member_id,
            "status": self.status or None,
            "slot_freed": self.slot_freed,
            "worktree": {
                "path": self.worktree_path,
                "branch": self.branch,
            }
            if self.worktree_path
            else None,
            "error": self.error_code or None,
            "reason": self.reason,
        }


def retire_member(
    team_id: str,
    member_id: str,
    *,
    agents: Sequence[Agent],
    snap: Snapshot,
    tmux: Tmux,
    force: bool = False,
    now: float | None = None,
    is_alive: AliveFn = pid_alive,
    is_descendant: DescendsFn = descends_from,
) -> RetireResult:
    """Stop a finished (or --force active) teammate's pane/process without deleting worktrees."""
    at = snap.taken_at if now is None else now
    team = load_team(team_id)
    if team is None:
        return RetireResult(
            False, 1, team_id, member_id, error_code="unknown_team", reason="team not found"
        )
    member = team.member(member_id)
    if member is None:
        return RetireResult(
            False,
            1,
            team_id,
            member_id,
            error_code="unknown_member",
            reason=f"unknown team member {member_id!r}",
        )
    if member.status == "running":
        sync_member(team, member, snap, tmux, is_descendant=is_descendant)
    if member.status in ("reserved", "launching", "running") and not force:
        return RetireResult(
            False,
            1,
            team_id,
            member_id,
            status=member.status,
            worktree_path=member.worktree_path,
            branch=member.branch,
            error_code="member_active",
            reason=(
                f"{member_id} is still {member.status}; collect its result first or pass --force"
            ),
        )

    matched, _, replaced = _match_member_session(member, snap, tmux, is_descendant=is_descendant)
    if matched is not None and not replaced:
        agent_obj = next((a for a in agents if a.id == member.agent), None)
        if agent_obj is not None:
            agent_obj.close(matched)

    pane_closed = True
    if member.pane and not replaced:
        state = tmux.pane_state(member.pane)
        if state is not None and not state.dead:
            same_pane = (not member.tty or state.tty == member.tty) and (
                member.root_pid <= 0 or state.pid == member.root_pid
            )
            if same_pane:
                pane_closed = tmux.kill_pane(member.pane)

    with lock_file(state_path(team_id)):
        fresh = load_team(team_id)
        if fresh is None:
            return RetireResult(
                False, 1, team_id, member_id, error_code="unknown_team", reason="team not found"
            )
        target = fresh.member(member_id)
        if target is None:
            return RetireResult(
                False,
                1,
                team_id,
                member_id,
                error_code="unknown_member",
                reason=f"unknown team member {member_id!r}",
            )
        if target.status in ("reserved", "launching", "running"):
            target.status = "cancelled"
            target.error = target.error or "retired by Lead"
        if pane_closed:
            target.pane = ""
            target.tty = ""
            target.root_pid = 0
            target.expires_at = 0.0
            target.retired = True
        _write_private_json(state_path(team_id), fresh.to_dict())
        updated = target

    live_keys = {s.key for s in snap.sessions if s.alive}
    freed = not _member_occupies_slot(updated, live_keys, tmux, at, is_alive)
    return RetireResult(
        True,
        0,
        team_id,
        member_id,
        status=updated.status,
        slot_freed=freed,
        worktree_path=updated.worktree_path,
        branch=updated.branch,
        reason="" if freed else "teammate process is still exiting",
    )


@dataclass(frozen=True)
class TeamWaitResult:
    ok: bool
    exit_code: int
    team_id: str
    status: TeamStatus | None
    completed: tuple[MemberResult, ...] = ()
    needs_input: tuple[str, ...] = ()
    timed_out: bool = False
    error_code: str = ""
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "ok": self.ok,
            "team_id": self.team_id,
            "timed_out": self.timed_out,
            "needs_input": list(self.needs_input),
            "completed": [r.to_dict() for r in self.completed],
            "status": self.status.to_dict() if self.status else None,
            "error": self.error_code or None,
            "reason": self.reason,
        }


def wait_for_team(
    team_id: str,
    *,
    load: LoadSnapshot,
    tmux: Tmux,
    cfg: config.RoutingConfig | None = None,
    any_member: bool = True,
    timeout: float | None = None,
    interval: float = 1.0,
    on_status: StatusCallback | None = None,
    diff_reader: DiffReader | None = None,
    is_descendant: DescendsFn = descends_from,
) -> TeamWaitResult:
    """Wait until any (or all) active teammates finish or need user input."""
    reader = _default_diff if diff_reader is None else diff_reader
    limit = DEFAULT_RESULT_TIMEOUT if timeout is None else max(timeout, 0.0)
    deadline = time.time() + limit
    step = max(interval, 0.05)
    tracked: list[str] | None = None
    last_notice = ""
    while True:
        now = time.time()
        snap = load(now)
        tmux.refresh(snap.sessions)
        team = load_team(team_id)
        if team is None:
            return TeamWaitResult(
                False, 1, team_id, None, error_code="unknown_team", reason="team not found"
            )
        st = team_status(team, snap, tmux, cfg=cfg, is_descendant=is_descendant)
        by_id = {m.member_id: m for m in st.members}
        if tracked is None:
            tracked = list(st.waiting_for_result)
        terminal = ("done", "failed", "cancelled")
        active = [mid for mid in tracked if mid in by_id and by_id[mid].state not in terminal]
        finished_ids = [mid for mid in tracked if mid in by_id and by_id[mid].state in terminal]
        needing = tuple(m.member_id for m in st.members if m.needs_input)
        done_condition = (
            not tracked or bool(needing) or (bool(finished_ids) if any_member else not active)
        )
        if done_condition:
            ids = finished_ids or [
                m.member_id for m in st.members if m.state in ("done", "failed", "cancelled")
            ]
            results = []
            for mid in ids:
                rec = team.member(mid)
                if rec is not None and mid in by_id:
                    results.append(_build_member_result(team, rec, by_id[mid], diff_reader=reader))
            return TeamWaitResult(
                True,
                0,
                team_id,
                st,
                completed=tuple(results),
                needs_input=needing,
            )
        if now >= deadline:
            return TeamWaitResult(
                False,
                124,
                team_id,
                st,
                needs_input=needing,
                timed_out=True,
                error_code="timeout",
                reason=f"timed out after {limit:.0f}s waiting for {', '.join(active)}",
            )
        if on_status is not None:
            msg = f"waiting for {', '.join(active)}"
            if msg != last_notice:
                on_status(msg)
                last_notice = msg
        time.sleep(min(step, max(0.01, deadline - time.time())))


@dataclass(frozen=True)
class DoctorCheck:
    name: str
    ok: bool
    detail: str
    hint: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "ok": self.ok,
            "detail": self.detail,
            "hint": self.hint or None,
        }


@dataclass(frozen=True)
class TeamDoctorReport:
    ok: bool
    executable: str
    checks: tuple[DoctorCheck, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "ok": self.ok,
            "executable": self.executable,
            "checks": [c.to_dict() for c in self.checks],
        }


def team_doctor(
    caller: CallerIdentity,
    agents: Sequence[Agent],
    snap: Snapshot,
    tmux: Tmux,
    cfg: config.RoutingConfig,
    *,
    cwd: str,
    executable: str = "",
    now: float | None = None,
    which: route.Which | None = None,
    is_alive: AliveFn = pid_alive,
) -> TeamDoctorReport:
    """Check whether this Lead shell can delegate, approve, and create worktrees."""
    at = snap.taken_at if now is None else now
    checks: list[DoctorCheck] = []
    exe = executable or shutil.which("caseback") or "caseback"
    checks.append(DoctorCheck("executable", True, exe))

    cfg_path = config.config_path()
    unreadable = any("can't read it" in w for w in cfg.warnings)
    if unreadable:
        checks.append(
            DoctorCheck(
                "config",
                False,
                f"cannot read {cfg_path}",
                "Run outside the agent sandbox or allow reading ~/.config/caseback/config.toml.",
            )
        )
    elif not cfg.teams.enabled:
        checks.append(
            DoctorCheck(
                "config",
                False,
                f"[teams] enabled is false in {cfg_path}",
                "Set [teams] enabled = true in config.toml.",
            )
        )
    else:
        checks.append(DoctorCheck("config", True, f"[teams] enabled ({cfg_path})"))

    checks.append(
        DoctorCheck(
            "tmux",
            tmux.running,
            "tmux server reachable" if tmux.running else "cannot reach tmux server",
            "" if tmux.running else "Ensure tmux is running and accessible outside the sandbox.",
        )
    )
    if cfg.teams.approve_writes or cfg.teams.approve_read_only:
        attached = tmux.running and tmux.has_attached_dashboard()
        checks.append(
            DoctorCheck(
                "dashboard",
                attached,
                "attached dashboard ready for approvals"
                if attached
                else "no attached caseback dashboard",
                "" if attached else "Keep caseback attached in tmux when delegating write tasks.",
            )
        )

    lead_check = verify_lead(caller, snap, tmux, cfg)
    if lead_check.ok and lead_check.team is not None:
        team = lead_check.team
        used = active_slots(team, snap, tmux, now=at, is_alive=is_alive)
        avail = max(0, cfg.teams.max_agents - used)
        retirable = retirable_members(team, snap, tmux, now=at, is_alive=is_alive)
        checks.append(DoctorCheck("caller", True, f"verified Lead for team {team.team_id[:8]}"))
        cap_hint = ""
        if avail == 0 and retirable:
            cap_hint = f"Retire finished teammates: caseback team retire {retirable[0]}"
        elif avail == 0:
            cap_hint = "Wait for an active teammate or increase [teams] max_agents."
        checks.append(
            DoctorCheck(
                "capacity",
                avail > 0,
                f"{used}/{cfg.teams.max_agents} slots used ({avail} available)",
                cap_hint,
            )
        )
    else:
        checks.append(
            DoctorCheck(
                "caller",
                False,
                f"{lead_check.error_code}: {lead_check.reason}",
                "Run from a Team Lead pane started with Ctrl-E, outside any restrictive sandbox.",
            )
        )

    root = teams_root()
    try:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        writable = os.access(root, os.W_OK)
    except OSError:
        writable = False
    checks.append(
        DoctorCheck(
            "storage",
            writable,
            f"writable ({root})" if writable else f"not writable ({root})",
            "" if writable else "Allow write access to ~/.cache/caseback/teams.",
        )
    )

    if cfg.teams.require_worktrees:
        try:
            tree = worktrees.plan(cwd, root_dir=cfg.teams.worktree_root or None)
        except worktrees.WorktreeError as exc:
            checks.append(
                DoctorCheck(
                    "worktrees",
                    False,
                    str(exc),
                    "Commit at least once for write delegations; read-only roles still work.",
                )
            )
        else:
            checks.append(DoctorCheck("worktrees", True, f"ready ({tree.path.parent})"))

    lead_agent = lead_check.team.lead.agent if (lead_check.ok and lead_check.team) else ""
    peers = available_teammates(lead_agent, cwd, agents, snap, cfg, now=at, which=which)
    eligible = [p for p in peers if not p.blocked_reason]
    detail = ", ".join(p.agent_name for p in eligible) if eligible else "no eligible teammates"
    checks.append(
        DoctorCheck(
            "teammates",
            bool(eligible),
            detail,
            "" if eligible else "Check provider usage limits, installs, or [projects] allow.",
        )
    )
    return TeamDoctorReport(ok=all(c.ok for c in checks), executable=exe, checks=tuple(checks))


def resolve_team_for_read(
    caller: CallerIdentity,
    tmux: Tmux,
    *,
    requested_team: str = "",
) -> tuple[TeamRecord | None, str]:
    """Resolve the team for read-only `status` / `result` commands.

    If invoked inside a team pane, uses that pane's team. Otherwise accepts an explicit
    `--team` ID, or the sole recorded team when only one exists.
    """
    if caller.session is not None and tmux.running:
        pane = tmux.panes.get(caller.session.key)
        tags = tmux.pane_tags.get(pane.id) if pane is not None else None
        if tags is not None and TEAM_ID.fullmatch(tags.team):
            team = load_team(tags.team)
            if team is not None:
                return team, ""
    if requested_team:
        team = load_team(requested_team)
        if team is None:
            return None, f"team {requested_team!r} not found"
        return team, ""
    all_teams = list_teams()
    if len(all_teams) == 1:
        return all_teams[0], ""
    if not all_teams:
        return None, "no Caseback team found"
    return None, "multiple teams exist; pass --team <team_id> or run from inside a team session"


# ── Phase 3: Lead brief, companion skill, and private shared notes ───────────

MAX_NOTES = 100
MAX_NOTE_CHARS = 1000


def install_team_skill() -> list[Path]:
    """Install the personal caseback-team skill without replacing existing files or symlinks."""
    name = Path("caseback-team") / "SKILL.md"
    source = (Path(__file__).parent / "skills" / name).read_bytes()
    claude = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude").expanduser()
    paths = [root / "skills" / name for root in (Path.home() / ".agents", claude)]
    for path in paths:
        if path.is_symlink() or (path.exists() and path.read_bytes() != source):
            raise FileExistsError(f"leaving existing skill untouched at {path}")
    for path in paths:
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("xb") as out:
                out.write(source)
    return paths


@dataclass(frozen=True)
class TeamNote:
    at: float
    author: str
    text: str

    def to_dict(self) -> dict[str, Any]:
        return {"at": self.at, "author": self.author, "text": self.text}


def notes_path(team_id: str) -> Path:
    return team_dir(team_id) / "notes.json"


_ANSI_CSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")


def _strip_terminal_controls(text: str) -> str:
    return clean(_ANSI_CSI.sub("", text))


def _clean_note_text(text: str) -> str:
    flat = " ".join(_strip_terminal_controls(text).split())
    return flat if len(flat) <= MAX_NOTE_CHARS else flat[: MAX_NOTE_CHARS - 1] + "…"


def read_notes(team_id: str) -> list[TeamNote]:
    if not TEAM_ID.fullmatch(team_id):
        return []
    raw = read_json(notes_path(team_id))
    if not isinstance(raw, list):
        return []
    out: list[TeamNote] = []
    for row in raw[-MAX_NOTES:]:
        if (
            isinstance(row, dict)
            and isinstance(row.get("at"), int | float)
            and isinstance(row.get("author"), str)
            and isinstance(row.get("text"), str)
        ):
            out.append(
                TeamNote(
                    at=float(row["at"]),
                    author=clean(row["author"]),
                    text=_clean_note_text(row["text"]),
                )
            )
    return out


def caller_author(team: TeamRecord, caller: CallerIdentity, tmux: Tmux) -> str:
    """Short label for who wrote a team note: 'lead', a member id, or 'terminal'."""
    if caller.session is not None:
        if team.lead.session_key and caller.session.key == team.lead.session_key:
            return "lead"
        for member in team.members:
            if member.session_key and caller.session.key == member.session_key:
                return member.member_id
        pane = tmux.panes.get(caller.session.key) if tmux.running else None
        if pane is not None:
            if pane.id == team.lead.pane:
                return "lead"
            for member in team.members:
                if pane.id == member.pane:
                    return member.member_id
    return "terminal"


def add_note(
    team_id: str,
    *,
    author: str,
    text: str,
    now: float | None = None,
) -> tuple[TeamNote | None, str]:
    """Append an explicit shared note under `~/.cache/caseback/teams/<id>/notes.json`."""
    body = _clean_note_text(text)
    if not body:
        return None, "note text is empty"
    if not TEAM_ID.fullmatch(team_id) or load_team(team_id) is None:
        return None, f"team {team_id!r} not found"
    note = TeamNote(
        at=time.time() if now is None else now,
        author=clean(author) or "unknown",
        text=body,
    )
    path = notes_path(team_id)
    with lock_file(state_path(team_id)):
        rows = [n.to_dict() for n in read_notes(team_id)]
        rows.append(note.to_dict())
        _write_private_json(path, rows[-MAX_NOTES:])
    return note, ""


@dataclass(frozen=True)
class TeammatePreview:
    agent: str
    agent_name: str
    model: str
    remaining_percent: float | None
    window: str = ""
    blocked_reason: str = ""


def available_teammates(
    lead_agent: str,
    project_cwd: str,
    agents: Sequence[Agent],
    snap: Snapshot,
    cfg: config.RoutingConfig,
    *,
    now: float | None = None,
    which: route.Which | None = None,
) -> list[TeammatePreview]:
    """Eligible teammates for a Lead in `project_cwd`, with headroom or why blocked."""
    at = snap.taken_at if now is None else now
    finder = shutil.which if which is None else which
    project = cfg.project(project_cwd)
    limits_by_agent = {lim.agent: lim for lim in snap.limits}
    high_blocked, _ = _high_usage_exclusions(snap, cfg.high_usage_percent, at)
    out: list[TeammatePreview] = []
    for agent in agents:
        if cfg.teams.cross_provider and agent.id == lead_agent:
            continue
        if not project.allows(agent.id):
            continue
        if not getattr(agent, "accepts_prompt", False):
            continue
        cmd = agent.start_command(project_cwd)
        if not cmd or finder(cmd[0]) is None:
            continue
        provider = cfg.provider(agent.id)
        lim = limits_by_agent.get(agent.id)
        remaining: float | None = None
        window = ""
        blocked = ""
        if lim is not None:
            active = [
                w for w in (lim.alert_windows or lim.windows) if not w.resets_at or w.resets_at > at
            ]
            if active:
                tight = max(active, key=lambda w: w.used_percent)
                remaining = max(0.0, 100.0 - tight.used_percent)
                window = tight.label
                if tight.used_percent >= 100.0:
                    blocked = f"exhausted ({tight.label})"
                elif agent.id in high_blocked:
                    blocked = f"{tight.label} at {tight.used_percent:.0f}% (high)"
        out.append(
            TeammatePreview(
                agent=agent.id,
                agent_name=agent.name,
                model=provider.model,
                remaining_percent=remaining,
                window=window,
                blocked_reason=blocked,
            )
        )
    return out


def lead_brief(
    *,
    team_id: str,
    lead_agent: str,
    project_cwd: str,
    strategy: str,
    read_only: bool,
    cfg: config.RoutingConfig,
    agents: Sequence[Agent],
    snap: Snapshot,
    task: str = "",
    now: float | None = None,
    which: route.Which | None = None,
) -> str:
    """Brief given to a newly launched Team Lead explaining roles, limits, and commands."""
    peers = available_teammates(lead_agent, project_cwd, agents, snap, cfg, now=now, which=which)
    eligible = [p for p in peers if not p.blocked_reason]
    peer_text = (
        ", ".join(
            f"{p.agent_name}"
            + (f" ({p.model})" if p.model else "")
            + (f" {p.remaining_percent:.0f}% left" if p.remaining_percent is not None else "")
            for p in eligible
        )
        if eligible
        else "none currently eligible"
    )
    roles = ", ".join(cfg.role_names())
    rules: list[str] = [
        f"max {cfg.teams.max_agents} agents total (including you)",
        "max depth 1 (teammates cannot delegate further)",
    ]
    if cfg.teams.cross_provider:
        rules.append("cross-provider delegation enabled")
    if cfg.teams.require_worktrees and not read_only:
        rules.append("write tasks require a Git worktree (--worktree)")
    if cfg.teams.approve_writes and not read_only:
        rules.append("write launches require user approval in the dashboard")
    if read_only:
        rules.append("team is read-only; all teammates inherit read-only mode")
    project = cfg.project(project_cwd)
    if project.allow is not None:
        rules.append(f"project allows: {', '.join(project.allow) or 'none'}")

    lines = [
        f"[Caseback Team Lead · team {team_id[:8]} · strategy {strategy}]",
        "You are the Lead of a Caseback team. The user chose Team mode to collaborate across "
        "providers: for non-trivial tasks, decompose independent workstreams early and delegate "
        "exploration, implementation, or independent review before doing everything yourself. "
        "Start independent delegations concurrently, retire finished teammates when you need "
        "slots, and own integration, verification, and the final answer. If a task is trivial or "
        "indivisible and better done solo, say briefly why.",
        f"Roles: {roles}. Eligible teammates: {peer_text}.",
        f"Rules: {'; '.join(rules)}.",
        "Commands (add --json --no-usage-commands for structured output):",
        '  caseback team delegate --role explore "question"',
        '  caseback team delegate --role code --worktree "focused task"',
        "  caseback team wait --any  (wait until any teammate finishes or needs input)",
        "  caseback team result --wait <member-id>",
        "  caseback team review <member-id>",
        "  caseback team retire <member-id>  (free a slot while keeping reply & worktree)",
        "  caseback team status",
        "  caseback team doctor  (diagnose sandbox, tmux, config or capacity blockers)",
        "  caseback team task list  (resume this project's saved board)",
        '  caseback team task add --role explore "question"',
        '  caseback team task add --after 1 --worktree "implementation task"',
        "  caseback team task run ID --wait  (retry ID for a failed task)",
        "Read saved tasks as context. Check the user's intent before running or retrying them.",
        '  caseback team note "shared finding"',
        "If a team command fails inside a sandboxed shell (e.g. teams_disabled or unknown_team), "
        "re-run it outside the sandbox or run `caseback team doctor --json`.",
        "Do not call `caseback ask` directly, and never merge, commit, or remove teammate "
        "worktrees without verifying the diff first.",
    ]
    cleaned_task = clean_prompt(_ANSI_CSI.sub("", task))
    cleaned_task = cleaned_task.replace("\x1b", "")
    if cleaned_task:
        lines += ["", f"Task: {cleaned_task}"]
    return "\n".join(lines)
