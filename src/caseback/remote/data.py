"""Allow-listed view of local state for the browser, plus opt-in interactive control.

Never forward the normal export. Read-only mode omits prompts, replies, paths and commands.
Interactive mode (`--control` + paired device) adds session context (model, branch, waiting
question, latest reply) and delivers messages via `caseback.send`.
"""

from __future__ import annotations

import hashlib
import os
import re
import secrets
import sqlite3
import threading
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from caseback import config, send, tasks, teams
from caseback.agents import registry
from caseback.agents.base import Agent, AgentOptions
from caseback.agents.process import in_foreground
from caseback.collect import gather
from caseback.export import dumps
from caseback.model import Session, Snapshot
from caseback.ui.text import clean, short_home
from caseback.ui.tmux import Tmux

Row = dict[str, Any]
_ANSI_CSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_MAX_REPLY_CHARS = 4000
_MAX_APPROVAL_PROMPT_CHARS = 32_000


def _clean_multiline(text: str, limit: int = _MAX_REPLY_CHARS) -> str:
    """Strip terminal escapes and control characters while keeping readable newlines."""
    no_ansi = _ANSI_CSI.sub("", text)
    cleaned = "".join(ch for ch in no_ansi if ch == "\n" or (ch.isprintable() and ch != "\r"))
    cleaned = cleaned.strip()
    if len(cleaned) <= limit:
        return cleaned
    return "…\n" + cleaned[-(limit - 2) :]


def _clean_approval_prompt(text: str) -> tuple[str, bool]:
    """Clean an approval prompt; return `(text, truncated)` without hiding unseen prefix."""
    no_ansi = _ANSI_CSI.sub("", text)
    cleaned = "".join(ch for ch in no_ansi if ch == "\n" or (ch.isprintable() and ch != "\r"))
    cleaned = cleaned.strip()
    if len(cleaned) <= _MAX_APPROVAL_PROMPT_CHARS:
        return cleaned, False
    return cleaned[:_MAX_APPROVAL_PROMPT_CHARS] + "\n…", True


def _demo_team() -> Row:
    return {
        "id": "demo",
        "project": "storefront",
        "lead": "Antigravity CLI",
        "members": 1,
        "requests": [{"provider": "Codex CLI", "role": "code", "read_only": False}],
        "tasks": [
            {"id": 1, "role": "explore", "state": "done", "after": []},
            {"id": 2, "role": "explore", "state": "done", "after": []},
            {"id": 3, "role": "code", "state": "running", "after": [1, 2]},
            {"id": 4, "role": "code", "state": "ready", "after": [1, 2]},
            {"id": 5, "role": "review", "state": "blocked", "after": [3, 4]},
        ],
    }


def _short_file_path(path: str, cwd: str) -> str:
    """Relative path inside `cwd`, else basename only — never leak home or parent paths."""
    norm_path = Path(os.path.normpath(path))
    if cwd:
        norm_cwd = Path(os.path.normpath(cwd))
        try:
            rel = norm_path.relative_to(norm_cwd)
            if ".." not in rel.parts:
                return clean(rel.as_posix())[:120]
        except ValueError:
            pass
    return clean(norm_path.name or path)[:120]


def _boards(
    snap: Snapshot,
    links: dict[str, str],
    alias: Callable[[str], str],
    names: Mapping[str, str],
    *,
    control: bool = False,
) -> list[Row]:
    if not links:
        return []
    pending = teams.pending_approvals(now=snap.taken_at)
    boards = []
    for tid in sorted(set(links.values())):
        team = teams.load_team(tid)
        if not team or team.team_id != tid or not team.project_cwd:
            continue
        try:
            # Never reconcile attempts, mark work done or consume a delegation.
            board = tasks.read(tasks.board_path(team.project_cwd))
        except (OSError, ValueError, RuntimeError, sqlite3.Error, tasks.BoardError):
            snap.problems["board"] = "unavailable"
            continue
        if team.lead.session_key:
            member_count = sum(t == tid and k != team.lead.session_key for k, t in links.items())
        else:
            known_members = {m.session_key for m in team.members if m.session_key}
            member_count = sum(t == tid and k in known_members for k, t in links.items())

        def _request_row(r: teams.ApprovalRequest) -> Row:
            item: Row = {
                "provider": names.get(r.agent) or clean(r.agent_name)[:40] or "Provider",
                "role": r.role if config.ROLE_NAME.fullmatch(r.role) else "task",
                "read_only": r.read_only,
            }
            if control:
                home = str(Path.home())
                prompt_text, truncated = _clean_approval_prompt(r.prompt)
                item.update(
                    {
                        "id": alias(f"approval:{r.team_id}:{r.request_id}"),
                        "fingerprint": r.fingerprint,
                        "model": clean(r.model)[:80],
                        "effort": clean(r.effort)[:30],
                        "cwd": clean(short_home(r.cwd, home))[:160] if r.cwd else "",
                        "worktree": clean(short_home(r.worktree_path, home))[:160]
                        if r.worktree_path
                        else "",
                        "branch": clean(r.branch)[:80],
                        "reason": clean(r.reason)[:200],
                        "prompt": prompt_text,
                        "prompt_truncated": truncated,
                        "expires_at": r.expires_at,
                    }
                )
            return item

        boards.append(
            {
                "id": alias(tid),
                "project": Path(team.project_cwd).name or "Project",
                "lead": names.get(team.lead.agent, team.lead.agent),
                "members": member_count,
                "requests": [_request_row(r) for r in pending if r.team_id == tid],
                "tasks": [
                    {"id": t.id, "role": t.role, "state": t.state, "after": t.after}
                    for t in board.values()
                ],
            }
        )
    return boards


def _safe_send_reason(reason: str) -> str:
    """Redact any echoed terminal prompt text before returning a readiness or send reason."""
    if not reason:
        return ""
    if "prompt box doesn't look empty" in reason:
        return "Prompt box is not empty in the terminal."
    return clean(reason)[:240]


def _session_row(
    s: Session,
    snap: Snapshot,
    *,
    alias: Callable[[str], str],
    instance_id: Callable[[Session], str],
    demo: bool,
    links: dict[str, str],
    control: bool,
    readiness: Mapping[str, tuple[bool, str]],
) -> Row:
    row: Row = {
        "id": alias(s.key),
        "project": Path(s.cwd).name or "Session",
        "agent": s.agent,
        "name": s.agent_name.removesuffix(" (demo)") if demo else s.agent_name,
        "state": s.status.value,
        "since": s.status_since,
        "reason": s.waiting_for.value if s.waiting_for else None,
        "team": alias(links[s.key]) if s.key in links else None,
        "activity": s.activity.sparkline(16, snap.taken_at) if s.activity else [],
    }
    if not control:
        return row
    a = s.activity
    can_send, send_reason = readiness.get(s.key, (False, "session is not ready"))
    row["instance"] = instance_id(s)
    row["title"] = clean(s.title or s.name)[:120]
    row["model"] = clean(a.model_id or a.model)[:80] if a else ""
    row["branch"] = clean(a.git_branch)[:80] if a else ""
    row["context_tokens"] = a.context_tokens if a else 0
    row["context_window"] = a.context_window if a else 0
    row["waiting_on"] = clean(a.waiting_on)[:300] if (a and a.waiting_on) else ""
    row["last_action"] = clean(a.last_action)[:200] if (a and a.last_action) else ""
    row["last_prompt"] = (
        _clean_multiline(a.last_prompt, limit=1500) if (a and a.last_prompt) else ""
    )
    row["last_response"] = _clean_multiline(a.last_response) if (a and a.last_response) else ""
    row["recap"] = clean(a.recap)[:500] if (a and a.recap) else ""
    row["recent"] = (
        [
            {"at": e.at, "kind": e.kind, "text": clean(e.text)[:160]}
            for e in reversed(list(a.recent)[-8:])
        ]
        if a
        else []
    )
    row["files"] = (
        [
            _short_file_path(p, s.cwd)
            for p, _ in sorted(a.files.items(), key=lambda kv: kv[1], reverse=True)[:10]
        ]
        if a
        else []
    )
    loop_call, loop_count = a.failing_again(snap.taken_at) if a else ("", 0)
    row["loop"] = {"call": clean(loop_call)[:120], "count": loop_count} if loop_count else None
    row["can_send"] = can_send
    row["send_reason"] = _safe_send_reason(send_reason)
    return row


def snapshot(
    snap: Snapshot,
    *,
    salt: bytes,
    demo: bool,
    links: dict[str, str],
    names: Mapping[str, str] | None = None,
    control: bool = False,
    readiness: Mapping[str, tuple[bool, str]] | None = None,
) -> bytes:
    def alias(key: str) -> str:
        return hashlib.blake2s(key.encode(errors="replace"), key=salt, digest_size=12).hexdigest()

    def instance_id(s: Session) -> str:
        raw = f"{s.key}:{s.pid}:{s.started_at:.6f}"
        return hashlib.blake2s(raw.encode(errors="replace"), key=salt, digest_size=12).hexdigest()

    agent_names = dict(names) if names else {}
    for s in snap.sessions:
        agent_names.setdefault(
            s.agent, s.agent_name.removesuffix(" (demo)") if demo else s.agent_name
        )
    boards = [_demo_team()] if demo else _boards(snap, links, alias, agent_names, control=control)
    ready_map = readiness or {}
    sessions = [
        _session_row(
            s,
            snap,
            alias=alias,
            instance_id=instance_id,
            demo=demo,
            links=links,
            control=control,
            readiness=ready_map,
        )
        for s in snap.sessions
        if s.alive
    ]
    limits = [
        {
            "agent": lim.agent,
            "name": lim.agent_name.removesuffix(" (demo)") if demo else lim.agent_name,
            "plan": lim.plan,
            "captured": lim.captured_at,
            "windows": [
                {"label": w.label, "used": w.used_percent, "reset": w.resets_at}
                for w in lim.windows
            ],
        }
        for lim in snap.limits
    ]
    payload: Row = {
        "demo": demo,
        "at": snap.taken_at,
        "partial": bool(snap.problems),
        "sessions": sessions,
        "limits": limits,
        "teams": boards,
    }
    if control:
        payload["control"] = True
    return dumps(payload).encode()


class RemoteState:
    """Thread-safe local state collector and opt-in tmux message bridge for Remote."""

    def __init__(
        self,
        *,
        demo: bool,
        agents: list[Agent] | None = None,
        problems: dict[str, str] | None = None,
        tmux: Tmux | None = None,
        tmux_factory: Callable[[], Tmux] | None = None,
        send_fn: Callable[..., send.SendResult] = send.send,
    ) -> None:
        self.demo = demo
        self.salt = secrets.token_bytes(32)
        self._lock = threading.Lock()
        self._send_fn = send_fn
        self._by_instance: dict[str, Session] = {}
        self._tmux_factory = tmux_factory
        if agents is not None:
            self.agents = agents
            self.problems = dict(problems or {})
            self.tmux = tmux
        elif demo:
            from caseback.demo import demo_agents  # noqa: PLC0415

            self.agents = list(demo_agents(home="/demo", started=time.time()))
            self.problems = {}
            self.tmux = None
        else:
            loaded = registry.load(options=AgentOptions(usage_commands=False))
            self.agents = loaded.agents
            self.problems = loaded.problems
            # No own tty. Never mark this process as an approving dashboard.
            self.tmux = Tmux(tty=None)
            if self._tmux_factory is None:
                self._tmux_factory = lambda: Tmux(tty=None)
        self.names = {a.id: a.name for a in self.agents}

    def alias(self, key: str) -> str:
        return hashlib.blake2s(
            key.encode(errors="replace"), key=self.salt, digest_size=12
        ).hexdigest()

    def instance_id(self, s: Session) -> str:
        raw = f"{s.key}:{s.pid}:{s.started_at:.6f}"
        return hashlib.blake2s(
            raw.encode(errors="replace"), key=self.salt, digest_size=12
        ).hexdigest()

    def _gather_locked(
        self, now: float, cfg: config.RoutingConfig | None = None
    ) -> tuple[Snapshot, config.RoutingConfig | None]:
        active_cfg = None if self.demo else (cfg or config.load_config())
        snap = gather(self.agents, now, self.problems, routing=active_cfg)
        if self.tmux is not None:
            self.tmux.refresh(snap.sessions)
        # Keep known process instances; only bind live unique processes to prevent silent
        # rebinding to a replacement PID/start_at.
        self._by_instance = {self.instance_id(s): s for s in snap.sessions if s.alive}
        return snap, active_cfg

    def _readiness_locked(
        self, snap: Snapshot, now: float, cfg: config.RoutingConfig | None
    ) -> dict[str, tuple[bool, str]]:
        if self.tmux is None:
            return {s.key: (False, "tmux is not available") for s in snap.sessions if s.alive}
        if cfg is None or not cfg.send_enabled:
            return {
                s.key: (False, "[send] enabled = true is required in config.toml")
                for s in snap.sessions
                if s.alive
            }
        out: dict[str, tuple[bool, str]] = {}
        counts: dict[str, int] = {}
        for s in snap.sessions:
            if s.alive:
                counts[s.key] = counts.get(s.key, 0) + 1
        for s in snap.sessions:
            if not s.alive:
                continue
            if counts[s.key] != 1:
                out[s.key] = (False, "session is open in multiple processes")
                continue
            _, issue = send.readiness(
                s, self.tmux, several_lines=False, now=now, in_fg=in_foreground
            )
            out[s.key] = (issue is None, _safe_send_reason(issue.reason) if issue else "")
        return out

    def read(self, *, control: bool = False) -> bytes:
        with self._lock:
            now = time.time()
            snap, active_cfg = self._gather_locked(now)
            # Runtime downgrade to read-only whenever [send] enabled is turned off.
            effective_control = (
                control and not self.demo and active_cfg is not None and active_cfg.send_enabled
            )
            readiness = self._readiness_locked(snap, now, active_cfg) if effective_control else None
            return snapshot(
                snap,
                salt=self.salt,
                demo=self.demo,
                links=self.tmux.teams if self.tmux else {},
                names=self.names,
                control=effective_control,
                readiness=readiness,
            )

    def send_message(self, session_alias: str, instance: str, message: str) -> send.SendResult:
        if self.demo:
            return send.SendResult("failed", 2, "sending is disabled in demo mode")
        cfg = config.load_config()
        if not cfg.send_enabled:
            return send.SendResult("failed", 2, "[send] enabled = true is required in config.toml")
        with self._lock:
            self._gather_locked(time.time(), cfg)
            target = self._by_instance.get(instance)
            duplicate = (
                target is not None
                and sum(1 for s in self._by_instance.values() if s.key == target.key) != 1
            )
        if target is None or self.alias(target.key) != session_alias:
            return send.SendResult(
                "failed", 1, "that session restarted or ended; reopen it before sending"
            )
        if duplicate:
            return send.SendResult("failed", 1, "session is open in multiple processes")

        def locked_load(at: float) -> Snapshot:
            with self._lock:
                snap, _ = self._gather_locked(at)
                return snap

        # Use an independent Tmux runner per delivery so send.send() never races with
        # RemoteState.tmux.refresh() during concurrent snapshot polling.
        delivery_tmux = self._tmux_factory() if self._tmux_factory is not None else self.tmux
        return self._send_fn(
            target.key,
            message,
            expected=target,
            load=locked_load,
            cfg=cfg,
            tmux=delivery_tmux,
            terminal=True,
            wait=False,
            queue=False,
        )

    def _validate_approval_request(
        self,
        req: teams.ApprovalRequest | None,
        fingerprint: str,
        decision: str,
        visible_teams: set[str],
    ) -> tuple[str, str] | None:
        if req is None or (self.tmux is not None and req.team_id not in visible_teams):
            return "not_found", "Approval request is no longer pending."
        if not secrets.compare_digest(req.fingerprint, fingerprint):
            return "approval_changed", "Approval details changed; refresh and review again."
        if decision == "approved":
            _, truncated = _clean_approval_prompt(req.prompt)
            if truncated:
                return (
                    "prompt_truncated",
                    "Prompt is too long to review fully on Remote; "
                    "approve in the terminal dashboard.",
                )
            if self.tmux is not None and not self.tmux.has_attached_dashboard():
                return (
                    "dashboard_required",
                    "No terminal dashboard is attached to launch the approved delegation.",
                )
        return None

    def decide_approval(
        self, approval_alias: str, fingerprint: str, decision: str, actor: str
    ) -> tuple[bool, str, str]:
        if self.demo:
            return False, "control_disabled", "Approvals are disabled in demo mode."
        cfg = config.load_config()
        if not cfg.send_enabled or not cfg.teams.enabled:
            return (
                False,
                "control_disabled",
                "Remote control and teams must both be enabled in config.toml.",
            )
        if decision not in ("approved", "denied"):
            return False, "invalid_request", "Decision must be approved or denied."
        now = time.time()
        with self._lock:
            self._gather_locked(now, cfg)
            visible_teams = set(self.tmux.teams.values()) if self.tmux is not None else set()
        pending = teams.pending_approvals(now=now)
        req = next(
            (
                r
                for r in pending
                if self.alias(f"approval:{r.team_id}:{r.request_id}") == approval_alias
            ),
            None,
        )
        problem = self._validate_approval_request(req, fingerprint, decision, visible_teams)
        if problem is not None:
            return False, problem[0], problem[1]
        assert req is not None
        actor_id = clean(actor)[:40] or "paired"
        decided, err = teams.decide_approval(
            req.team_id,
            req.request_id,
            decision=decision,
            consumer_id=f"remote:{actor_id}",
            now=now,
        )
        return (
            (True, decision, "")
            if decided is not None
            else (False, "not_recorded", clean(err)[:200] or "Approval could not be recorded.")
        )


def reader(*, demo: bool) -> Callable[[], bytes]:
    state = RemoteState(demo=demo)
    return state.read
