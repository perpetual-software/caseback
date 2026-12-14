"""The Antigravity CLI adapter."""

from __future__ import annotations

import time
from collections.abc import Callable
from pathlib import Path

from caseback.agents import process
from caseback.agents.antigravity import models, processes, store, usage
from caseback.agents.antigravity.sessions import (
    AGENT_ID,
    AGENT_NAME,
    CONVERSATION_ID,
    Finder,
    SessionReader,
)
from caseback.agents.base import Agent, AgentOptions, clean_prompt
from caseback.model import Conversation, ModelOption, Session, Status, UsageLimits


def default_root() -> Path:
    return Path.home() / ".gemini" / "antigravity-cli"


class AntigravityCLI(Agent):
    """Google's Antigravity CLI (`agy`), read from `~/.gemini/antigravity-cli`."""

    id = AGENT_ID
    name = AGENT_NAME
    chooses_model = True
    effort_option = "--effort={effort}"
    accepts_prompt = True
    supports_read_only = True

    def __init__(
        self,
        options: AgentOptions | None = None,
        *,
        root: Path | None = None,
        find: Finder | None = None,
        run_usage: usage.Runner | None = None,
        run_models: models.Runner | None = None,
        end: Callable[..., str | None] | None = None,
        was_replaced: Callable[[str, float], bool] | None = None,
    ) -> None:
        super().__init__(options)
        self.root = root or default_root()
        self._reader = SessionReader(self.root, find or processes.find, options=self.options)
        self._usage = usage.UsageReader(self.options.usage_commands, run_usage or usage.run_usage)
        self._models = models.ModelList(run_models or models.run_models)
        self._running = False  # whether agy ran at the last look
        self._end = end or process.end
        self._was_replaced = was_replaced or process.replaced_since
        self._replaced_at: dict[float, bool] = {}  # process start -> agy replaced since
        self._replaced_checked = 0.0

    def available(self) -> bool:
        try:
            return (self.root / "conversation_summaries.db").is_file()
        except OSError:
            return False

    def sessions(self, now: float) -> list[Session]:
        found = self._reader.sessions(now)
        self._running = any(s.alive for s in found)
        for s in found:  # agy updates itself in place; its sessions don't say which version
            s.update = "newer" if s.alive and s.pid and self._replaced(s.started_at) else ""
        return found

    def _replaced(self, started_at: float) -> bool:
        """`agy` was replaced after then, looked up at most every 30 seconds."""
        now = time.monotonic()
        if now - self._replaced_checked >= 30 or not self._replaced_checked:
            self._replaced_at.clear()
            self._replaced_checked = now
        if started_at not in self._replaced_at:
            self._replaced_at[started_at] = self._was_replaced("agy", started_at)
        return self._replaced_at[started_at]

    def usage_limits(self, now: float) -> UsageLimits | None:
        return self._usage.limits(self.id, self.name, now, agy_running=self._running)

    def recent(self, limit: int) -> list[Conversation]:
        found = sorted(store.summaries(self.root).values(), key=lambda s: -s.modified)
        return [
            Conversation(self.id, s.conversation_id, s.title, s.cwd, s.modified)
            for s in found
            if not s.nested and s.cwd and CONVERSATION_ID.fullmatch(s.conversation_id)
        ][:limit]

    def start_command(self, cwd: str) -> list[str] | None:
        return ["agy"]

    def start_with(
        self,
        cwd: str,
        *,
        model: str = "",
        name: str = "",
        prompt: str = "",
        read_only: bool = False,
    ) -> list[str] | None:
        command = ["agy"]
        if model:
            command.append(f"--model={model}")
        if read_only:
            command.append("--mode=plan")
        cleaned = clean_prompt(prompt)
        if cleaned:
            command.append(f"--prompt-interactive={cleaned}")
        return command

    def models(self) -> list[ModelOption]:
        return self._models.get()

    def restart_command(self, session: Session) -> list[str] | None:
        """Its conversation, if it has one, whatever its status (a summary not written yet
        leaves it looking new); afresh only if it has none."""
        if session.session_id:
            command = self.resume_command(
                Conversation(session.agent, session.session_id, session.title, session.cwd, 0.0)
            )
        elif session.status is Status.NEW:
            command = self.start_command(session.cwd)
        else:
            return None
        if command and session.read_only:  # never back with more access than it had
            command += self.read_only_args()
        return command

    def read_only_args(self) -> list[str]:
        return ["--mode=plan"]

    def resume_command(self, conversation: Conversation) -> list[str] | None:
        if not CONVERSATION_ID.fullmatch(conversation.session_id):
            return None
        return ["agy", "--conversation", conversation.session_id]

    def close(self, session: Session) -> str | None:
        if not session.alive:
            return "it has already ended"
        return self._end(session.pid, program="agy", started_at=session.started_at)
