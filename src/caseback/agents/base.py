"""The interface every agent adapter implements.

An adapter knows one coding agent (Claude Code, Codex CLI, Antigravity CLI):
where it keeps its state and how to read it, and,
optionally, how to start or resume a session. It turns that state into the
agent-neutral types in `caseback.model`. Nothing outside the adapter's own
package reads agent files.

The smallest useful adapter sets `id` and `name` and implements `available`
and `sessions`. See docs/adding-an-agent.md.
"""

from __future__ import annotations

import re
from abc import ABC, abstractmethod
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from caseback.model import Conversation, ModelOption, Session, Status, UsageLimits

AGENT_ID = re.compile(r"^[a-z][a-z0-9-]{1,30}$")

Command = Callable[[Sequence[str]], int]
"""An agent-specific CLI command: takes its arguments, returns an exit code."""


@dataclass(frozen=True)
class AgentOptions:
    """Choices the user makes once, which every adapter honours where it can."""

    include_exited: bool = False  # also list sessions whose process has gone
    include_desktop: bool = False  # also list sessions run by a desktop app, not a terminal
    usage_commands: bool = True  # may run an agent's own command to read its usage limits


# what a model id from an agent's own files may look like before it goes into a command
MODEL_ID = re.compile(r"[A-Za-z0-9][\w.:/@+\[\]-]{0,127}")


def plain_model_id(text: str) -> bool:
    """True if `text` reads as a model id ("gpt-6.2-sol", "claude-opus-5-5[1m]"), not
    something else written where one was expected."""
    return bool(MODEL_ID.fullmatch(text))


class Agent(ABC):
    """Base class for agent adapters."""

    id: str = ""  # short, lowercase, stable: used on the command line and in JSON
    name: str = ""  # for people: "Claude Code"
    env: tuple[str, ...] = ()  # environment variables a session started by caseback keeps
    chooses_model: bool = False  # `start_with` starts a new session on the model asked for
    names_sessions: bool = False  # `start_with` gives a new session the name asked for

    def __init__(self, options: AgentOptions | None = None) -> None:
        self.options = options or AgentOptions()

    @abstractmethod
    def available(self) -> bool:
        """True if this agent has been used on this machine (its state folder exists).

        Must be cheap: it decides which agents the dashboard watches by default.
        """

    @abstractmethod
    def sessions(self, now: float) -> list[Session]:
        """The agent's sessions right now.

        Called every refresh (every 2 seconds by default), so cache what you can.
        Skip files you don't understand instead of raising: agents change
        their formats without notice.
        """

    def usage_limits(self, now: float) -> UsageLimits | None:
        """Account-wide usage limits, if the agent exposes them."""
        return None

    def recent(self, limit: int) -> list[Conversation]:
        """Past conversations, most recent first, for picking one up again.

        Optional. Read as little as you can: this runs when someone asks to resume.
        """
        return []

    def start_command(self, cwd: str) -> list[str] | None:
        """The command that starts a new session in `cwd`, or None if it can't.

        caseback runs it in a new tmux pane in `cwd`, with the variables named in
        `env` copied from its own environment, and never types into it after.
        """
        return None

    def start_with(self, cwd: str, *, model: str = "", name: str = "") -> list[str] | None:
        """`start_command`, on `model` and named `name` where given ("" for the agent's
        own choice). Optional: set `chooses_model` and `names_sessions` to say which
        you honour, and `n` asks for them. Only offer a name the agent keeps itself."""
        return self.start_command(cwd)

    def models(self) -> list[ModelOption]:
        """Models to offer when starting a session, best first (the agent's default is
        always offered too, and any typed in). Called while `n` is open, so return at
        once: what's found so far, finding the rest in the background."""
        return []

    def resume_command(self, conversation: Conversation) -> list[str] | None:
        """The command that picks `conversation` up again, run in its folder."""
        return None

    def restart_command(self, session: Session) -> list[str] | None:
        """The command that brings `session` back once closed, run in its folder: by
        default the one that resumes its conversation. Used to restart a session on
        a newer version of the agent, or to pick up changed settings. A session with
        no conversation yet has nothing to resume, so it starts afresh in its folder."""
        if session.status is Status.NEW:
            return self.start_command(session.cwd)
        return self.resume_command(
            Conversation(session.agent, session.session_id, session.title, session.cwd, 0.0)
        )

    def restart_refused(self, session: Session) -> str:
        """Why `restart_command` gives nothing for `session`, in a few words, if there is
        a reason better than that this agent can't be restarted (optional)."""
        return ""

    def close(self, session: Session) -> str | None:
        """End one of this agent's running sessions, after the user said yes.

        Optional. Ask the agent's process to stop (`caseback.agents.process.end`
        checks it is still the session's first); its conversation stays saved.
        Returns None once asked, else why not, for the user.
        """
        return "caseback can't close these sessions"

    def commands(self) -> dict[str, Command]:
        """Extra CLI commands, run as `caseback <id> <command>`."""
        return {}


AgentFactory = Callable[[AgentOptions], Agent]
