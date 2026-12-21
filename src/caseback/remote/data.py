"""A separate, allow-listed view of local state for the browser.

Never forward the normal export. It contains prompts, paths and commands.
"""

from __future__ import annotations

import hashlib
import secrets
import sqlite3
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from caseback import config, tasks, teams
from caseback.agents import registry
from caseback.agents.base import AgentOptions
from caseback.collect import gather
from caseback.export import dumps
from caseback.model import Snapshot
from caseback.ui.text import clean
from caseback.ui.tmux import Tmux

Row = dict[str, Any]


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


def _boards(
    snap: Snapshot,
    links: dict[str, str],
    alias: Callable[[str], str],
    names: Mapping[str, str],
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
        boards.append(
            {
                "id": alias(tid),
                "project": Path(team.project_cwd).name or "Project",
                "lead": names.get(team.lead.agent, team.lead.agent),
                "members": member_count,
                "requests": [
                    {
                        "provider": names.get(r.agent) or clean(r.agent_name)[:40] or "Provider",
                        "role": r.role if config.ROLE_NAME.fullmatch(r.role) else "task",
                        "read_only": r.read_only,
                    }
                    for r in pending
                    if r.team_id == tid
                ],
                "tasks": [
                    {"id": t.id, "role": t.role, "state": t.state, "after": t.after}
                    for t in board.values()
                ],
            }
        )
    return boards


def snapshot(
    snap: Snapshot,
    *,
    salt: bytes,
    demo: bool,
    links: dict[str, str],
    names: Mapping[str, str] | None = None,
) -> bytes:
    def alias(key: str) -> str:
        return hashlib.blake2s(key.encode(errors="replace"), key=salt, digest_size=12).hexdigest()

    agent_names = dict(names) if names else {}
    for s in snap.sessions:
        agent_names.setdefault(
            s.agent, s.agent_name.removesuffix(" (demo)") if demo else s.agent_name
        )
    boards = [_demo_team()] if demo else _boards(snap, links, alias, agent_names)
    sessions = [
        {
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
    return dumps(
        {
            "demo": demo,
            "at": snap.taken_at,
            "partial": bool(snap.problems),
            "sessions": sessions,
            "limits": limits,
            "teams": boards,
        }
    ).encode()


def reader(*, demo: bool) -> Callable[[], bytes]:
    salt = secrets.token_bytes(32)
    problems: dict[str, str] = {}
    if demo:
        from caseback.demo import demo_agents  # noqa: PLC0415

        agents = demo_agents(home="/demo", started=time.time())
        tmux = None
    else:
        loaded = registry.load(options=AgentOptions(usage_commands=False))
        agents, problems = loaded.agents, loaded.problems
        # No own tty. Never mark this process as an approving dashboard.
        tmux = Tmux(tty=None)

    names = {a.id: a.name for a in agents}

    def read() -> bytes:
        cfg = None if demo else config.load_config()
        snap = gather(agents, time.time(), problems, routing=cfg)
        if tmux is not None:
            tmux.refresh(snap.sessions)
        return snapshot(snap, salt=salt, demo=demo, links=tmux.teams if tmux else {}, names=names)

    return read
