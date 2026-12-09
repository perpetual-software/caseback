"""What can be started from the live view: a new session, or a past one picked up.

Each agent says how (`Agent.start_command`, `Agent.resume_command`); this module
only gathers the choices. Starting them is tmux's job (`caseback.ui.tmux`).
"""

from __future__ import annotations

import os
import time
from collections.abc import Collection, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from caseback.agents.base import Agent
from caseback.ui.text import clean, duration, short_home

RECENT = 40  # conversations to look back through
RECENT_FOLDERS = 200  # conversations to find folders in
SUBFOLDERS = 100  # most folders listed inside any one folder


@dataclass(frozen=True)
class Choice:
    label: str  # what you pick by: a folder, or a conversation's title
    detail: str  # muted, after it
    cwd: str
    command: tuple[str, ...]
    env: tuple[str, ...] = ()  # variable names to keep
    agent: str = ""  # the agent's id


class Launcher:
    def __init__(self, agents: Sequence[Agent], home: str, here: str) -> None:
        self.agents = agents
        self.home = home
        self.here = here  # the folder caseback was started in
        self._starters: list[Agent] | None = None  # worked out once per `new`

    def new(self) -> list[Choice]:
        """Folders to start a session in.

        Where you started caseback, then the folders you've used with any agent,
        most recent first, then the folders inside those (your repos, usually).
        """
        self._starters = None  # which agents you've used lately may have changed
        now = time.time()
        used: dict[str, float] = {}
        for agent in self.agents:
            for c in agent.recent(RECENT_FOLDERS):
                used[c.cwd] = max(used.get(c.cwd, 0.0), c.last_active)
        folders: list[tuple[str, str]] = [(self.here, "where caseback started")]
        by_use = sorted(used, key=lambda cwd: used[cwd], reverse=True)
        folders += [(cwd, f"used {duration(max(now - used[cwd], 0))} ago") for cwd in by_use]
        for cwd in by_use:
            if cwd != self.home:  # everything under your home folder is too much; type ~/
                folders += [(child, "") for child in subfolders(cwd)]
        return self.choices(folders)

    def browse(self, typed: str) -> list[Choice]:
        """Folders matching a path being typed: `~/Code/` lists what's in ~/Code."""
        path = typed.replace("~", self.home, 1) if typed.startswith("~") else typed
        base, _, prefix = path.rpartition("/")
        base = base or "/"
        folders = []
        if not prefix and Path(path).is_dir():
            folders.append((path.rstrip("/") or "/", "this folder"))
        folders += [(child, "") for child in subfolders(base, prefix)]
        return self.choices(folders)

    def starters(self) -> list[Agent]:
        """Agents that can start a session, the one used most recently first."""
        if self._starters is None:
            self._starters = self._order_starters()
        return self._starters

    def _order_starters(self) -> list[Agent]:
        able = [a for a in self.agents if a.start_command(self.here) is not None]
        if len(able) < 2:
            return able
        latest = {a.id: max((c.last_active for c in a.recent(1)), default=0.0) for a in able}
        return sorted(able, key=lambda a: -latest[a.id])

    def choices(self, folders: Sequence[tuple[str, str]]) -> list[Choice]:
        """One choice per folder, without repeats, to start the first starter in.

        With several agents, `agents_in` offers them all once a folder is chosen.
        """
        starters = self.starters()
        if not starters:
            return []
        agent = starters[0]
        out: list[Choice] = []
        seen: set[str] = set()
        for cwd, note in folders:
            command = agent.start_command(cwd)
            if command is None or cwd in seen or not Path(cwd).is_dir():
                continue
            seen.add(cwd)
            label = short_home(cwd, self.home)
            out.append(Choice(label, note, cwd, tuple(command), agent.env, agent.id))
        return out

    def agents_in(self, folder: Choice) -> list[Choice]:
        """Each agent that can start in the chosen folder, the one used last first."""
        out = []
        for agent in self.starters():
            command = agent.start_command(folder.cwd)
            if command is not None:
                out.append(
                    Choice(
                        agent.name, folder.label, folder.cwd, tuple(command), agent.env, agent.id
                    )
                )
        return out

    def resume(self, running: Collection[str]) -> list[Choice]:
        """Past conversations that aren't running, most recent first.

        With conversations from more than one agent, each says whose it is.
        """
        now = time.time()
        found: list[tuple[float, Choice, str]] = []
        for agent in self.agents:
            for c in agent.recent(RECENT):
                command = agent.resume_command(c)
                if command is None or c.key in running or not Path(c.cwd).is_dir():
                    continue
                ago = f"{duration(max(now - c.last_active, 0))} ago"
                detail = f"{short_home(c.cwd, self.home)}  ·  {ago}"
                choice = Choice(clean(c.title), detail, c.cwd, tuple(command), agent.env, agent.id)
                found.append((c.last_active, choice, agent.name))
        found.sort(key=lambda f: f[0], reverse=True)
        if len({name for _, _, name in found}) > 1:
            return [replace(c, detail=f"{c.detail}  ·  {name}") for _, c, name in found]
        return [c for _, c, _ in found]


def subfolders(path: str, prefix: str = "") -> list[str]:
    """Folders inside `path` whose names start with `prefix`, by name.

    Hidden ones are left out unless the prefix asks for them.
    """
    try:
        with os.scandir(path) as entries:
            names = [
                e.name for e in entries
                if e.name.lower().startswith(prefix.lower())
                and (prefix.startswith(".") or not e.name.startswith("."))
                and e.is_dir()
            ]  # fmt: skip
    except OSError:
        return []
    return [str(Path(path) / name) for name in sorted(names, key=str.lower)[:SUBFOLDERS]]
