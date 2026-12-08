"""Checks every agent adapter must pass. Plugin authors can run them too:

    from caseback.agents.contract import check_agent

    def test_my_adapter_follows_the_contract(tmp_path):
        assert check_agent(MyAgent(root=tmp_path)) == []

The checks use only the public interface, so they work on any adapter.
"""

from __future__ import annotations

import time

from caseback.agents.base import AGENT_ID, Agent
from caseback.model import Session, Status, UsageLimits


def check_agent(agent: Agent, now: float | None = None) -> list[str]:
    """Everything wrong with `agent`, as sentences. An empty list means it passes."""
    now = time.time() if now is None else now
    problems: list[str] = []
    if not AGENT_ID.match(agent.id or ""):
        problems.append(f"id {agent.id!r} must be lowercase letters, digits and dashes")
    if not agent.name:
        problems.append("name is empty")
    if not isinstance(agent.available(), bool):
        problems.append("available() must return a bool")

    try:
        sessions = agent.sessions(now)
    except Exception as exc:
        return [*problems, f"sessions() raised {exc!r}; adapters must not raise"]
    if not isinstance(sessions, list):
        return [*problems, "sessions() must return a list"]
    keys = set()
    for s in sessions:
        if not isinstance(s, Session):
            problems.append(f"sessions() returned {type(s).__name__}, not Session")
            continue
        where = f"session {s.key}"
        if s.agent != agent.id or s.agent_name != agent.name:
            problems.append(f"{where}: agent/agent_name must be the adapter's id and name")
        if not isinstance(s.status, Status):
            problems.append(f"{where}: status must be a Status")
        if s.status is Status.EXITED and s.alive:
            problems.append(f"{where}: an exited session can't be alive")
        if s.key in keys:
            problems.append(f"{where}: duplicate key")
        keys.add(s.key)

    try:
        limits = agent.usage_limits(now)
    except Exception as exc:
        problems.append(f"usage_limits() raised {exc!r}")
    else:
        if limits is not None and not isinstance(limits, UsageLimits):
            problems.append("usage_limits() must return UsageLimits or None")
        elif limits is not None and limits.agent != agent.id:
            problems.append("usage_limits().agent must be the adapter's id")

    for name, command in agent.commands().items():
        if not name or not callable(command):
            problems.append(f"command {name!r} is not callable")
    return problems
