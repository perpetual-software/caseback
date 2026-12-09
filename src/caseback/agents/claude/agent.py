"""The Claude Code adapter."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from caseback.agents import process
from caseback.agents.base import Agent, AgentOptions, Command
from caseback.agents.claude import history, limits, statusline
from caseback.agents.claude.sessions import AGENT_ID, AGENT_NAME, SessionReader, config_dir
from caseback.agents.process import pid_alive
from caseback.model import Conversation, Session, UsageLimits

TERMINAL_ENTRYPOINTS = frozenset({"cli", ""})  # "": older versions, all terminal ones


class ClaudeCode(Agent):
    """Anthropic's Claude Code CLI, read from `~/.claude` (or `$CLAUDE_CONFIG_DIR`)."""

    id = AGENT_ID
    name = AGENT_NAME
    env = ("CLAUDE_CONFIG_DIR",)

    def __init__(
        self,
        options: AgentOptions | None = None,
        *,
        root: Path | None = None,
        is_alive: Callable[[int], bool] = pid_alive,
        limits_file: Path | None = None,
        end: Callable[..., str | None] = process.end,
    ) -> None:
        super().__init__(options)
        self.root = root or config_dir()
        self.limits_file = limits_file
        self._reader = SessionReader(self.root, self.options, is_alive)
        self._end = end

    def available(self) -> bool:
        try:
            return (self.root / "sessions").is_dir() or (self.root / "projects").is_dir()
        except OSError:
            return False

    def sessions(self, now: float) -> list[Session]:
        return self._reader.sessions(now)

    def usage_limits(self, now: float) -> UsageLimits | None:
        return limits.load(self.id, self.name, self.limits_file)

    def recent(self, limit: int) -> list[Conversation]:
        return history.recent(
            self.root / "projects", limit, include_desktop=self.options.include_desktop
        )

    def start_command(self, cwd: str) -> list[str] | None:
        return ["claude"]

    def resume_command(self, conversation: Conversation) -> list[str] | None:
        if not history.SESSION_ID.fullmatch(conversation.session_id):
            return None
        return ["claude", "--resume", conversation.session_id]

    def close(self, session: Session) -> str | None:
        # only sessions run in a terminal: an app's (the desktop app, an IDE) are its own
        if session.entrypoint not in TERMINAL_ENTRYPOINTS:
            return "it belongs to the app that started it: close it there"
        return self._end(session.pid, program="claude", started_at=session.started_at)

    def commands(self) -> dict[str, Command]:
        return {"statusline": statusline.main}
