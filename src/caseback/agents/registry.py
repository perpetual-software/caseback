"""Finds agent adapters: the built-in ones, plus any installed as plugins.

A plugin is any installed package that declares an entry point in the
`caseback.agents` group pointing at an `Agent` subclass:

    [project.entry-points."caseback.agents"]
    example = "caseback_example:ExampleAgent"

Adapters are imported only when used, so a broken plugin can't stop caseback
from starting. It is reported instead.
"""

from __future__ import annotations

import importlib
from dataclasses import dataclass
from importlib.metadata import entry_points

from caseback.agents.base import AGENT_ID, Agent, AgentOptions

ENTRY_POINT_GROUP = "caseback.agents"

BUILT_IN = {
    "antigravity": "caseback.agents.antigravity:AntigravityCLI",
    "claude": "caseback.agents.claude:ClaudeCode",
    "codex": "caseback.agents.codex:CodexCLI",
}


@dataclass(frozen=True)
class AgentSpec:
    id: str
    target: str  # "module:Class"
    origin: str  # "built-in", or the distribution that provides the plugin

    def load(self) -> type[Agent]:
        module_name, _, attr = self.target.partition(":")
        obj = getattr(importlib.import_module(module_name), attr)
        if not (isinstance(obj, type) and issubclass(obj, Agent)):
            raise TypeError(f"{self.target} is not a caseback Agent subclass")
        if obj.id != self.id:
            raise TypeError(f"{self.target} has id {obj.id!r}, registered as {self.id!r}")
        return obj


def specs() -> dict[str, AgentSpec]:
    """Every known adapter by id. Built-ins win if a plugin reuses their id."""
    found: dict[str, AgentSpec] = {}
    for ep in entry_points(group=ENTRY_POINT_GROUP):
        origin = ep.dist.name if ep.dist else "plugin"
        found[ep.name] = AgentSpec(ep.name, ep.value, origin)
    for agent_id, target in BUILT_IN.items():
        found[agent_id] = AgentSpec(agent_id, target, "built-in")
    return {k: found[k] for k in sorted(found) if AGENT_ID.match(k)}


LOAD_FAILED = "failed to load"  # how a problem says an adapter couldn't be loaded


@dataclass
class Loaded:
    agents: list[Agent]
    problems: dict[str, str]  # adapter id -> why it couldn't be loaded


def load(
    selected: list[str] | None = None,
    options: AgentOptions | None = None,
    known: dict[str, AgentSpec] | None = None,
) -> Loaded:
    """Instantiate the adapters to watch.

    With `selected`, exactly those ids (unknown ids are problems). Without it,
    every adapter whose agent is `available()` on this machine.
    """
    options = options or AgentOptions()
    known = specs() if known is None else known
    wanted = selected if selected is not None else list(known)
    out = Loaded([], {})
    for agent_id in wanted:
        spec = known.get(agent_id)
        if spec is None:
            out.problems[agent_id] = f"no such agent (known: {', '.join(known) or 'none'})"
            continue
        try:
            agent = spec.load()(options)
            if selected is None and not agent.available():
                continue
        except Exception as exc:  # a plugin must never take the dashboard down
            out.problems[agent_id] = f"{LOAD_FAILED}: {exc}"
            continue
        out.agents.append(agent)
    return out
