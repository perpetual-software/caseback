"""Gathers one `Snapshot` from every agent being watched."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace

from caseback.agents.base import Agent
from caseback.agents.io import git_branch
from caseback.agents.registry import LOAD_FAILED
from caseback.config import RoutingConfig
from caseback.model import Snapshot, UsageLimits, sort_sessions


def _with_plan(
    agent: Agent, limits: UsageLimits, routing: RoutingConfig, *, background: bool
) -> UsageLimits:
    """Prefer an explicit label. Only ask the CLI when the usage report lacks one."""
    plan = routing.provider(agent.id).plan or limits.plan
    if not plan:
        try:
            plan = agent.subscription_plan(background=background)
        except Exception:  # an optional lookup must never hide usable windows
            return limits
    return replace(limits, plan=plan) if plan and plan != limits.plan else limits


def gather(
    agents: Sequence[Agent],
    now: float,
    problems: dict[str, str] | None = None,
    *,
    routing: RoutingConfig | None = None,
    background: bool = False,
) -> Snapshot:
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
                if routing is not None:
                    limits = _with_plan(agent, limits, routing, background=background)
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
