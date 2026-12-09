"""What can be started from the live view: a new session, or a past one picked up.

Each agent says how (`Agent.start_command`, `Agent.resume_command`); this module
only gathers the choices. Starting them is tmux's job (`caseback.ui.tmux`).
"""

from __future__ import annotations

import time
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from pathlib import Path

from caseback.agents.base import Agent
from caseback.ui.text import clean, duration, short_home

RECENT = 40  # conversations to look back through


@dataclass(frozen=True)
class Choice:
    label: str  # what you pick by: a folder, or a conversation's title
    detail: str  # muted, after it
    cwd: str
    command: tuple[str, ...]
    env: tuple[str, ...] = ()  # variable names to keep


class Launcher:
    def __init__(self, agents: Sequence[Agent], home: str, here: str) -> None:
        self.agents = agents
        self.home = home
        self.here = here  # the folder caseback was started in

    def new(self) -> list[Choice]:
        """Folders to start a session in: where you started caseback, then recent ones."""
        out: list[Choice] = []
        seen: set[tuple[str, str]] = set()
        for agent in self.agents:
            folders = [self.here] + [c.cwd for c in agent.recent(RECENT)]
            for cwd in folders:
                command = agent.start_command(cwd)
                if command is None or (agent.id, cwd) in seen or not Path(cwd).is_dir():
                    continue
                seen.add((agent.id, cwd))
                detail = agent.name + ("  (where caseback started)" if cwd == self.here else "")
                out.append(
                    Choice(short_home(cwd, self.home), detail, cwd, tuple(command), agent.env)
                )
        return out

    def resume(self, running: Collection[str]) -> list[Choice]:
        """Past conversations that aren't running, most recent first."""
        now = time.time()
        found = []
        for agent in self.agents:
            for c in agent.recent(RECENT):
                command = agent.resume_command(c)
                if command is None or c.key in running or not Path(c.cwd).is_dir():
                    continue
                ago = f"{duration(max(now - c.last_active, 0))} ago"
                detail = f"{short_home(c.cwd, self.home)}  ·  {ago}"
                choice = Choice(clean(c.title), detail, c.cwd, tuple(command), agent.env)
                found.append((c.last_active, choice))
        return [choice for _, choice in sorted(found, key=lambda f: f[0], reverse=True)]
