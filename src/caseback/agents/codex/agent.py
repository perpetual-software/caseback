"""The Codex CLI adapter."""

from __future__ import annotations

import json
import os
import re
import time
from collections.abc import Callable, Mapping
from pathlib import Path

from caseback.agents import process
from caseback.agents.base import Agent, AgentOptions, clean_prompt, plain_model_id
from caseback.agents.codex.sessions import (
    AGENT_ID,
    AGENT_NAME,
    COMMAND,
    CONVERSATION_ID,
    Finder,
    Known,
    SessionReader,
)
from caseback.model import Conversation, ModelOption, Session, Status, UsageLimits

VERSION = re.compile(r"^\d+(\.\d+)+$")
INSTALLED_CHECK_SECONDS = 30


def default_root() -> Path:
    home = os.environ.get("CODEX_HOME")
    return Path(home).expanduser() if home else Path.home() / ".codex"


def installed_version(path: Path | None) -> str:
    """The version of Codex at `path` (the `codex` on PATH, links followed), or "".

    Homebrew keeps it in `Caskroom/codex/<version>/`, Codex's own installer in
    `releases/<version>-<platform>/`, and npm beside the package.json of `@openai/codex`.
    """
    if path is None:
        return ""
    parts = path.parts
    for i, part in enumerate(parts[:-1]):
        if part == "Caskroom" and i + 2 < len(parts) and parts[i + 1] == "codex":
            return parts[i + 2] if VERSION.fullmatch(parts[i + 2]) else ""
        if part == "releases" and i + 1 < len(parts):
            release = parts[i + 1].split("-", 1)[0]
            return release if VERSION.fullmatch(release) else ""
    for folder in list(path.parents)[:8]:
        try:
            package = json.loads((folder / "package.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(package, dict) and package.get("name") == "@openai/codex":
            found = package.get("version")
            return found if isinstance(found, str) and VERSION.fullmatch(found) else ""
    return ""


def newer(installed: str, running: str) -> bool:
    if not (VERSION.fullmatch(installed) and VERSION.fullmatch(running)):
        return False
    return tuple(map(int, installed.split("."))) > tuple(map(int, running.split(".")))


class CodexCLI(Agent):
    """OpenAI's Codex CLI, read from `~/.codex` (or `$CODEX_HOME`)."""

    id = AGENT_ID
    name = AGENT_NAME
    env = ("CODEX_HOME",)
    chooses_model = True
    effort_option = '--config=model_reasoning_effort="{effort}"'
    accepts_prompt = True
    supports_read_only = True
    session_env = "CODEX_THREAD_ID"  # in each command it runs, from its shared server

    def __init__(
        self,
        options: AgentOptions | None = None,
        *,
        root: Path | None = None,
        find: Finder | None = None,
        end: Callable[..., str | None] | None = None,
        program: Callable[[str], Path | None] | None = None,
        was_replaced: Callable[[str, float], bool] | None = None,
    ) -> None:
        super().__init__(options)
        self.root = root or default_root()
        kwargs = {"find": find} if find else {}
        self._reader = SessionReader(self.root, options=self.options, **kwargs)
        self._end = end or process.end
        self._program = program or process.program_path
        self._was_replaced = was_replaced or process.replaced_since
        self._installed = ("", 0.0)

    def available(self) -> bool:
        try:
            return (self.root / "sessions").is_dir() or (self.root / "thread-writer-locks").is_dir()
        except OSError:
            return False

    def sessions(self, now: float) -> list[Session]:
        found = self._reader.sessions(now)
        installed = self.installed()
        for s in found:
            # a conversation's file names the Codex that wrote it, which a resume may not
            # update: only a process started before Codex was replaced runs an older one
            restartable = self._reader.known.get(s.key) in (Known.HELD, Known.FRESH)
            older = restartable and s.alive and newer(installed, s.version or "0.0")
            replaced = older and self._was_replaced(COMMAND, s.started_at)
            s.update = installed if replaced else ""
        return found

    def installed(self) -> str:
        version, checked = self._installed
        if not checked or time.monotonic() - checked >= INSTALLED_CHECK_SECONDS:
            version = installed_version(self._program(COMMAND))
            self._installed = (version, time.monotonic())
        return version

    def session_certainty(self) -> Mapping[str, str]:
        return {key: str(val) for key, val in self._reader.known.items()}

    def usage_limits(self, now: float) -> UsageLimits | None:
        """The plan's limits, as Codex last heard them with a reply."""
        # the newest Codex heard, from a session here or another conversation's file
        windows, at, plan = max(
            self._reader.limits, self._reader.newest_limits(now), key=lambda f: f[1]
        )
        if not windows:
            return None
        return UsageLimits(self.id, self.name, at, windows, plan=plan)

    def recent(self, limit: int) -> list[Conversation]:
        return self._reader.recent(limit)

    def start_command(self, cwd: str) -> list[str] | None:
        return [COMMAND]

    def start_with(
        self,
        cwd: str,
        *,
        model: str = "",
        name: str = "",
        prompt: str = "",
        read_only: bool = False,
    ) -> list[str] | None:
        command = [COMMAND]
        if model:
            command.append(f"--model={model}")
        if read_only:
            command.append("--sandbox=read-only")
        cleaned = clean_prompt(prompt)
        if cleaned:
            command += ["--", cleaned]
        return command

    def read_only_args(self) -> list[str]:
        return ["--sandbox=read-only"]

    def models(self) -> list[ModelOption]:
        """The models Codex lists for you, from the list it keeps (`models_cache.json`)."""
        return listed_models(self.root / "models_cache.json")

    def restart_command(self, session: Session) -> list[str] | None:
        """Only for a session whose conversation caseback is sure of: a guess could close
        one conversation and open another in its place."""
        known = self._reader.known.get(session.key)
        if known is Known.FRESH and session.status is Status.NEW:
            command = self.start_command(session.cwd)
        elif known is Known.HELD:
            command = super().restart_command(session)
            model = session.activity.model if session.activity else ""
            if command and plain_model_id(model):  # on the model it was on
                command.append(f"--model={model}")
        else:
            return None
        if command and session.read_only:  # never back with more access than it had
            command += self.read_only_args()
        return command

    def restart_refused(self, session: Session) -> str:
        known = self._reader.known.get(session.key)
        if known is Known.GUESSED:
            return "caseback can only guess which conversation it's on"
        if known is Known.UNKNOWN:
            return "caseback doesn't know which conversation it's on yet"
        return ""

    def resume_command(self, conversation: Conversation) -> list[str] | None:
        if not CONVERSATION_ID.fullmatch(conversation.session_id):
            return None
        return [COMMAND, "resume", conversation.session_id]

    def close(self, session: Session) -> str | None:
        if not session.alive:
            return "it has already ended"
        return self._end(session.pid, program=COMMAND, started_at=session.started_at)


def listed_models(path: Path) -> list[ModelOption]:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return []
    found = data.get("models") if isinstance(data, dict) else None
    listed = [
        m for m in found if isinstance(m, dict)
        and isinstance(m.get("slug"), str) and m["slug"]
        and m.get("visibility") == "list"
    ] if isinstance(found, list) else []  # fmt: skip
    listed.sort(key=_priority)
    return [
        ModelOption(
            m["slug"],
            detail=m["description"] if isinstance(m.get("description"), str) else "",
        )
        for m in listed
    ]


def _priority(model: dict[str, object]) -> int:
    priority = model.get("priority")
    return priority if isinstance(priority, int) else 999
