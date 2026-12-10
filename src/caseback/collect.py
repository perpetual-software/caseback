"""Gathers one `Snapshot` from every agent being watched."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace

from caseback.agents.base import Agent
from caseback.agents.io import git_branch
from caseback.agents.registry import LOAD_FAILED
from caseback.model import Snapshot, sort_sessions


def gather(agents: Sequence[Agent], now: float, problems: dict[str, str] | None = None) -> Snapshot:
    """Sessions and limits from every agent.

    `problems` carries earlier ones, such as adapters that failed to load (keyed by id,
    since they have no name yet). Problems found here are keyed by the agent's name.

    An adapter that raises is reported under `problems` and the rest carry on:
    one agent changing its file format must not blank the whole dashboard.
    """
    snap = Snapshot(
        taken_at=now,
        watching=[a.name for a in agents],
        agent_ids=[a.id for a in agents],
        problems=dict(problems or {}),
        # an adapter that failed to load can't say which of its sessions are running
        unread=[k for k, why in (problems or {}).items() if why.startswith(LOAD_FAILED)],
    )
    for agent in agents:
        errors = []
        try:
            snap.sessions += agent.sessions(now)
        except Exception as exc:
            errors.append(f"couldn't read sessions: {exc}")
            snap.unread.append(agent.id)
        try:
            limits = agent.usage_limits(now)
        except Exception as exc:
            errors.append(f"couldn't read usage limits: {exc}")
        else:
            if limits is not None and limits.windows:
                snap.limits.append(limits)
        if errors:
            snap.problems[agent.name] = "; ".join(errors)
    # The git branch, for adapters whose agent doesn't record it (agy): read from
    # .git/HEAD on every refresh, so a branch switch shows. Set on a copy: the
    # adapter keeps its own activity, and would otherwise never be asked again.
    branches: dict[str, str] = {}
    for s in snap.sessions:
        if s.activity is not None and not s.activity.git_branch and s.cwd:
            if s.cwd not in branches:
                branches[s.cwd] = git_branch(s.cwd)
            if branches[s.cwd]:
                s.activity = replace(s.activity, git_branch=branches[s.cwd])
    snap.sessions = sort_sessions(snap.sessions)
    return snap
