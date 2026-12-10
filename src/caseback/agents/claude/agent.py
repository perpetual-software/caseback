"""The Claude Code adapter."""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable
from pathlib import Path

from caseback.agents import process
from caseback.agents.base import Agent, AgentOptions, Command
from caseback.agents.claude import history, limits, statusline
from caseback.agents.claude.sessions import AGENT_ID, AGENT_NAME, SessionReader, config_dir
from caseback.agents.process import pid_alive
from caseback.model import Conversation, ModelOption, Session, UsageLimits

TERMINAL_ENTRYPOINTS = frozenset({"cli", ""})  # "": older versions, all terminal ones
# Claude Code's aliases for its latest models (`claude --model`); a full model name can
# be typed in instead
MODEL_ALIASES = (
    ModelOption("fable", detail="the latest Fable"),
    ModelOption("opus", detail="the latest Opus"),
    ModelOption("sonnet", detail="the latest Sonnet"),
    ModelOption("haiku", detail="the latest Haiku"),
)
# modes a restart carries over; bypassing permissions is left for you to turn on again
KEPT_MODES = frozenset({"acceptEdits", "auto", "plan", "dontAsk"})
VERSION = re.compile(r"^\d+(\.\d+)+$")
INSTALLED_CHECK_SECONDS = 30  # how long to trust what was found installed


def installed_version(path: Path | None) -> str:
    """The version of Claude Code at `path` (the `claude` on PATH), or "".

    The native installer links `claude` to `versions/<version>`; npm installs it
    beside its package.json.
    """
    if path is None:
        return ""
    if path.parent.name == "versions" and VERSION.fullmatch(path.name):
        return path.name
    try:
        package = json.loads((path.parent / "package.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    version = package.get("version") if isinstance(package, dict) else None
    if package.get("name") == "@anthropic-ai/claude-code" and isinstance(version, str):
        return version if VERSION.fullmatch(version) else ""
    return ""


def newer(installed: str, running: str) -> bool:
    """True if version `installed` is newer than `running`; False if either is unclear."""
    if not (VERSION.fullmatch(installed) and VERSION.fullmatch(running)):
        return False
    return tuple(map(int, installed.split("."))) > tuple(map(int, running.split(".")))


class ClaudeCode(Agent):
    """Anthropic's Claude Code CLI, read from `~/.claude` (or `$CLAUDE_CONFIG_DIR`)."""

    id = AGENT_ID
    name = AGENT_NAME
    env = ("CLAUDE_CONFIG_DIR",)
    chooses_model = True
    names_sessions = True  # --name: Claude Code shows it, and keeps it on resume

    def __init__(
        self,
        options: AgentOptions | None = None,
        *,
        root: Path | None = None,
        is_alive: Callable[[int], bool] = pid_alive,
        limits_file: Path | None = None,
        end: Callable[..., str | None] = process.end,
        program: Callable[[str], Path | None] | None = None,
    ) -> None:
        super().__init__(options)
        self.root = root or config_dir()
        self.limits_file = limits_file
        self._reader = SessionReader(self.root, self.options, is_alive)
        self._end = end
        self._program = program or process.program_path
        self._installed = ("", 0.0)  # the version on PATH, and when it was looked up

    def available(self) -> bool:
        try:
            return (self.root / "sessions").is_dir() or (self.root / "projects").is_dir()
        except OSError:
            return False

    def sessions(self, now: float) -> list[Session]:
        found = self._reader.sessions(now)
        installed = self.installed()
        for s in found:
            terminal = s.entrypoint in TERMINAL_ENTRYPOINTS  # an app updates its own
            s.update = installed if terminal and s.alive and newer(installed, s.version) else ""
        return found

    def installed(self) -> str:
        """The version `claude` would start now, looked up now and then."""
        version, checked = self._installed
        if time.monotonic() - checked >= INSTALLED_CHECK_SECONDS or not checked:
            version = installed_version(self._program("claude"))
            self._installed = (version, time.monotonic())
        return version

    def usage_limits(self, now: float) -> UsageLimits | None:
        return limits.load(self.id, self.name, self.limits_file)

    def recent(self, limit: int) -> list[Conversation]:
        return history.recent(
            self.root / "projects", limit, include_desktop=self.options.include_desktop
        )

    def start_command(self, cwd: str) -> list[str] | None:
        return ["claude"]

    def start_with(self, cwd: str, *, model: str = "", name: str = "") -> list[str] | None:
        command = ["claude"]
        if model:
            command.append(f"--model={model}")
        if name:
            command.append(f"--name={name}")
        return command

    def models(self) -> list[ModelOption]:
        return list(MODEL_ALIASES)

    def resume_command(self, conversation: Conversation) -> list[str] | None:
        if not history.SESSION_ID.fullmatch(conversation.session_id):
            return None
        return ["claude", "--resume", conversation.session_id]

    def restart_command(self, session: Session) -> list[str] | None:
        """Resume it, in the permission mode it was in (switched to with Shift-Tab, say)."""
        command = super().restart_command(session)
        mode = session.activity.permission_mode if session.activity else ""
        if command and mode in KEPT_MODES and command[1:2] == ["--resume"]:
            command += ["--permission-mode", mode]
        return command

    def close(self, session: Session) -> str | None:
        # only sessions run in a terminal: an app's (the desktop app, an IDE) are its own
        if session.entrypoint not in TERMINAL_ENTRYPOINTS:
            return "it belongs to the app that started it: close it there"
        return self._end(session.pid, program="claude", started_at=session.started_at)

    def commands(self) -> dict[str, Command]:
        return {"statusline": statusline.main}
