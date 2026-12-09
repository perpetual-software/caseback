"""The Antigravity CLI adapter."""

from __future__ import annotations

from pathlib import Path

from caseback.agents.antigravity import processes, store
from caseback.agents.antigravity.sessions import (
    AGENT_ID,
    AGENT_NAME,
    CONVERSATION_ID,
    Finder,
    SessionReader,
)
from caseback.agents.base import Agent, AgentOptions
from caseback.model import Conversation, Session


def default_root() -> Path:
    return Path.home() / ".gemini" / "antigravity-cli"


class AntigravityCLI(Agent):
    """Google's Antigravity CLI (`agy`), read from `~/.gemini/antigravity-cli`."""

    id = AGENT_ID
    name = AGENT_NAME

    def __init__(
        self,
        options: AgentOptions | None = None,
        *,
        root: Path | None = None,
        find: Finder = processes.find,
    ) -> None:
        super().__init__(options)
        self.root = root or default_root()
        self._reader = SessionReader(self.root, find)

    def available(self) -> bool:
        return (self.root / "conversation_summaries.db").is_file()

    def sessions(self, now: float) -> list[Session]:
        return self._reader.sessions(now)

    def recent(self, limit: int) -> list[Conversation]:
        found = sorted(store.summaries(self.root).values(), key=lambda s: -s.modified)
        return [
            Conversation(self.id, s.conversation_id, s.title, s.cwd, s.modified)
            for s in found
            if not s.nested and s.cwd and CONVERSATION_ID.fullmatch(s.conversation_id)
        ][:limit]

    def start_command(self, cwd: str) -> list[str] | None:
        return ["agy"]

    def resume_command(self, conversation: Conversation) -> list[str] | None:
        if not CONVERSATION_ID.fullmatch(conversation.session_id):
            return None
        return ["agy", "--conversation", conversation.session_id]
