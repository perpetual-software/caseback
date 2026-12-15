"""What can be started from the live view: a new session, or a past one picked up.

Each agent says how (`Agent.start_command`, `Agent.resume_command`); this module
only gathers the choices. Starting them is tmux's job (`caseback.ui.tmux`).
"""

from __future__ import annotations

import os
import time
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from caseback import learning
from caseback.agents.base import Agent, plain_model_id
from caseback.ui.text import clean, duration, short_home
from caseback.worktrees import Worktree

RECENT = 40  # conversations to look back through
RECENT_FOLDERS = 200  # conversations to find folders in
SUBFOLDERS = 100  # most folders listed inside any one folder
MAX_NAME = 80  # characters in a session's name


@dataclass(frozen=True)
class TeamLaunchSpec:
    """Metadata recorded under `~/.cache/caseback/teams/<id>/` once a Team Lead starts."""

    team_id: str
    project_cwd: str
    strategy: str
    agent: str
    model: str
    effort: str
    read_only: bool
    cwd: str = ""  # Lead's actual working directory (e.g. its worktree when started with Ctrl-G)


@dataclass(frozen=True)
class Choice:
    label: str  # what you pick by: a folder, or a conversation's title
    detail: str  # muted, after it
    cwd: str
    command: tuple[str, ...]
    env: tuple[str, ...] = ()  # variable names to keep
    agent: str = ""  # the agent's id
    fresh: bool = False  # a new session, which can be asked about before it starts
    model: str | None = None  # for a new session: None until asked, "" for the default
    name: str | None = None  # likewise its name
    parent: str = ""  # parent session key, for cross-provider handoffs (H)
    role: str = ""  # routing role tag, for tmux pane metadata
    team: str = ""  # opaque 32-hex Caseback team id, for tmux pane metadata
    team_lead: TeamLaunchSpec | None = None
    worktree: Worktree | None = None
    launch: learning.Launch | None = None
    auto: bool = False  # open the routing preview in this folder


@dataclass(frozen=True)
class Question:
    """One more thing to ask about a new session before starting it."""

    title: str
    options: Callable[[], list[Choice]]  # asked again while open: some arrive late
    typed: Callable[[str], Choice]  # what you typed, as a choice
    typed_first: bool = False  # offer what you typed before the options


class Launcher:
    def __init__(self, agents: Sequence[Agent], home: str, here: str) -> None:
        self.agents = agents
        self.home = home
        self.here = here  # the folder caseback was started in
        self._starters: list[Agent] | None = None  # worked out once per `new`
        self._used: dict[str, float] = {}  # folder -> when last used, as of `new`

    def new(self) -> list[Choice]:
        """The folders you've used with any agent, most recent first (`n`, then Ctrl-R).

        Where you started caseback comes first. Also notes when each was used, for
        `browse` to show.
        """
        self._starters = None  # which agents you've used lately may have changed
        now = time.time()
        used: dict[str, float] = {}
        for agent in self.agents:
            for c in agent.recent(RECENT_FOLDERS):
                used[c.cwd] = max(used.get(c.cwd, 0.0), c.last_active)
        self._used = used
        folders: list[tuple[str, str]] = [(self.here, "where caseback started")]
        by_use = sorted(used, key=lambda cwd: used[cwd], reverse=True)
        folders += [(cwd, self._when_used(cwd, now)) for cwd in by_use]
        return self.choices(folders)

    def browse(self, typed: str) -> list[Choice]:
        """The folders in a typed path: `~/Code/` lists what's in ~/Code, `~/Code/pe` the
        ones there starting with "pe". Each is labelled by its name; `./` is the folder
        itself, to start a session right there."""
        path = typed.replace("~", self.home, 1) if typed.startswith("~") else typed
        base, _, prefix = path.rpartition("/")
        base = base or "/"
        now = time.time()
        out = []
        if not prefix and Path(base).is_dir() and os.access(base, os.R_OK | os.X_OK):
            out += self.choices([(base, "start here")], label="./")
        for child in subfolders(base, prefix):
            out += self.choices(
                [(child, self._when_used(child, now))], label=f"{Path(child).name}/"
            )
        return out

    def folder_path(self, cwd: str) -> str:
        """A folder as typed into the picker to browse it: `~/Code/`."""
        return short_home(cwd, self.home).rstrip("/") + "/"

    def up(self, typed: str) -> str:
        """The typed path of the folder above the one being browsed."""
        path = typed.replace("~", self.home, 1) if typed.startswith("~") else typed
        base = path.rpartition("/")[0] or "/"
        return self.folder_path(str(Path(base).parent))

    def _when_used(self, cwd: str, now: float) -> str:
        last = self._used.get(cwd)
        return f"used {duration(max(now - last, 0))} ago" if last else ""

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

    def choices(self, folders: Sequence[tuple[str, str]], label: str = "") -> list[Choice]:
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
            shown = label or short_home(cwd, self.home)
            out.append(Choice(shown, note, cwd, tuple(command), agent.env, agent.id, fresh=True))
        return out

    def agents_in(self, folder: Choice) -> list[Choice]:
        """Each agent that can start in the chosen folder, the one used last first."""
        out = []
        for agent in self.starters():
            command = agent.start_command(folder.cwd)
            if command is not None:
                out.append(
                    Choice(
                        agent.name, folder.label, folder.cwd, tuple(command), agent.env, agent.id,
                        fresh=True,
                    )
                )  # fmt: skip
        return out

    def question(self, choice: Choice) -> Question | None:
        """What to ask next about a new session: its model, then its name, where its agent
        can take them. None once there's nothing more to ask."""
        agent = next((a for a in self.agents if a.id == choice.agent), None)
        if not choice.fresh or agent is None:
            return None
        where = short_home(choice.cwd, self.home)
        if choice.model is None and getattr(agent, "chooses_model", False):

            def models() -> list[Choice]:
                default = replace(choice, model="", label="default", detail=f"{agent.name}'s own")
                listed = [
                    replace(
                        choice, model=m.id, label=clean(m.label or m.id), detail=clean(m.detail)
                    )
                    for m in agent.models()
                    if plain_model_id(m.id)  # read from the agent's files: checked
                ]
                return [default, *listed]

            def model_typed(text: str) -> Choice:
                return replace(choice, model=text, label=clean(text), detail="as typed")

            return Question(f"{agent.name} in {where}, on", models, model_typed)
        if choice.name is None and getattr(agent, "names_sessions", False):
            nameless = replace(choice, name="", label="no name", detail="")

            def named(text: str) -> Choice:
                text = " ".join(clean(text).split())[:MAX_NAME]
                return replace(choice, name=text, label=text, detail="⏎ to start")

            return Question(f"{agent.name} in {where}, named", lambda: [nameless], named, True)
        return None

    def ready(self, choice: Choice) -> Choice | None:
        """`choice` with the command that starts it as asked; None if its agent can't."""
        agent = next((a for a in self.agents if a.id == choice.agent), None)
        if not choice.fresh or agent is None:
            return choice
        command = agent.start_with(choice.cwd, model=choice.model or "", name=choice.name or "")
        return replace(choice, command=tuple(command)) if command else None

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
