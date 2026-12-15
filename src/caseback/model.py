"""The agent-neutral data every view draws from.

Agents (Claude Code, Codex CLI, Antigravity CLI) are adapters in `caseback.agents`. Each one turns
whatever its agent leaves on disk into these types. Views and the CLI only
ever see these types, so they never need to know which agent a session
belongs to.

Fields an agent can't provide keep their empty default ("" or 0), and views
leave them out.
"""

from __future__ import annotations

import os
import re
from collections import Counter, deque
from collections.abc import Collection
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Literal

RECENT_EVENTS = 12
MAX_RESPONSE_CHARS = 65_536

EventKind = Literal["prompt", "tool", "said", "error", "compact"]


class Status(StrEnum):
    WAITING = "waiting"  # blocked on the user, usually a permission prompt
    BUSY = "busy"  # working on a turn
    WATCHING = "watching"  # turn over, but a command it left running will wake it
    IDLE = "idle"  # finished its turn, ready for the next prompt
    NEW = "new"  # running, but no conversation yet
    EXITED = "exited"  # the process has gone
    OTHER = "other"  # a state caseback doesn't know; `Session.raw_status` says what


# How sessions are ordered on screen: the ones that need you first.
STATUS_ORDER = {s: i for i, s in enumerate(Status)}


class WaitReason(StrEnum):
    """What a waiting session needs from the user."""

    PERMISSION = "permission"  # approve or refuse a tool call
    QUESTION = "question"  # answer a question the agent asked
    PLAN = "plan"  # approve a plan before the agent starts
    INPUT = "input"  # something else, or the agent didn't say


@dataclass(frozen=True)
class Event:
    at: float
    kind: EventKind
    text: str


@dataclass
class Tokens:
    input: int = 0
    output: int = 0
    cache_read: int = 0  # input served from the provider's prompt cache
    cache_write: int = 0  # input written to the prompt cache


@dataclass
class SubAgent:
    """A sub-agent working for a session, as far as its agent records it."""

    agent_id: str = ""
    kind: str = ""  # its type, such as "Explore" or "general-purpose"
    description: str = ""  # what it was asked to do, in a few words
    model: str = ""
    background: bool = False  # runs on after the session's turn ends
    started_at: float = 0.0
    last_active: float = 0.0
    context_tokens: int = 0  # how full its own context is
    output_tokens: int = 0
    tool_calls: int = 0
    last_action: str = ""


@dataclass
class Activity:
    """What a session has done so far."""

    model: str = ""  # short display name, e.g. "opus-5-5"
    model_id: str = ""  # the provider's full model id
    permission_mode: str = ""
    git_branch: str = ""
    context_tokens: int = 0  # size of the most recent request
    peak_context_tokens: int = 0
    context_window: int = 0  # the model's window if the agent knows it; 0 = guess
    compacts_at: int = 0  # where the agent compacts the context, short of the window; 0: unknown
    compactions: int = 0  # how often the conversation has been compacted
    cache_expires_at: float = 0.0  # when its prompt cache goes cold, if the agent says
    tokens: Tokens = field(default_factory=Tokens)
    tools: Counter[str] = field(default_factory=Counter)
    errors: int = 0
    files: dict[str, float] = field(default_factory=dict)  # edited path -> last edit; newest last
    turn_durations_ms: list[int] = field(default_factory=list)
    last_turn_end: float = 0.0
    last_prompt: str = ""
    last_prompt_at: float = 0.0
    last_action: str = ""
    last_response: str = ""  # full text of the agent's most recent reply, bounded
    response_final: bool = False  # explicit provider end-of-turn marker on this text
    last_response_at: float = 0.0  # when it was written, if the agent says
    last_error: str = ""  # synthetic/API error on the latest turn, if any
    last_written: float = 0.0  # when the agent last wrote anything for this session
    waiting_on: str = ""  # the call or question the session is waiting on, if known
    agents_running: int = 0  # sub-agents working for this session, including background ones
    background_agents: int = 0  # of those, how many run on after the session's turn ends
    recap: str = ""  # the agent's own summary of the session, if it writes one
    subagents: list[SubAgent] = field(default_factory=list)  # the running ones
    recap_at: float = 0.0
    tool_calls_per_minute: Counter[int] = field(default_factory=Counter)  # epoch minute -> calls
    recent: deque[Event] = field(default_factory=lambda: deque(maxlen=RECENT_EVENTS))
    failures: deque[tuple[float, str]] = field(default_factory=lambda: deque(maxlen=50))

    def as_subagent(
        self, agent_id: str, *, kind: str, description: str, started_at: float, background: bool
    ) -> SubAgent:
        return SubAgent(
            agent_id=agent_id,
            kind=kind,
            description=description,
            model=self.model,
            started_at=started_at,
            background=background,
            last_active=self.last_written,
            context_tokens=self.context_tokens,
            output_tokens=self.tokens.output,
            tool_calls=self.tools.total(),
            last_action=self.last_action,
        )

    def set_response(self, text: str, at: float = 0.0, *, final: bool = False) -> None:
        """Record the agent's latest reply text, bounded to `MAX_RESPONSE_CHARS`, and
        when it was written (`at`, from the agent's own record; 0 if it doesn't say)."""
        stripped = text.strip()
        if stripped:
            self.last_response = stripped[:MAX_RESPONSE_CHARS]
            self.last_response_at = at
            self.response_final = final
            self.last_error = ""

    def failed(self, at: float, call: str = "") -> None:
        """Count a failed call; `call` says which ("Bash: make test"), if known."""
        self.errors += 1
        if call:
            self.failures.append((at, call))

    def failing_again(self, now: float) -> tuple[str, int]:
        """The call that failed most in the last ten minutes, and how often, if that is
        three times or more: the session may be going round in circles."""
        recent = Counter(call for at, call in self.failures if now - at <= LOOP_SECONDS)
        call, times = recent.most_common(1)[0] if recent else ("", 0)
        return (call, times) if times >= LOOP_FAILURES else ("", 0)

    def sparkline(self, minutes: int, now: float) -> list[int]:
        """Tool calls in each of the last `minutes` minutes, oldest first."""
        current = int(now // 60)
        return [self.tool_calls_per_minute.get(current - i, 0) for i in range(minutes - 1, -1, -1)]


LOOP_FAILURES, LOOP_SECONDS = 3, 600.0  # the same call failing this often, this soon
QUIET_AFTER = 300.0  # seconds a busy session can write nothing before it's called quiet


def quiet_since(s: Session, now: float) -> float:
    """When a busy session last wrote anything, if it has written nothing for a while
    with no tool or sub-agent running that would explain it; else 0. It may be thinking
    hard, waiting out a rate limit, or stuck."""
    a = s.activity
    if s.status is not Status.BUSY or a is None or not a.last_written or a.waiting_on:
        return 0.0
    if a.agents_running and len(a.subagents) < a.agents_running:
        return 0.0  # a sub-agent caseback can't see may be working
    last = max([a.last_written, *(sub.last_active for sub in a.subagents)])
    return last if now - last >= QUIET_AFTER else 0.0


@dataclass
class Session:
    """One agent session.

    Some agents record which sessions are running and in what state (Claude Code
    keeps a file per process). Others only write conversation files; their
    adapters infer `alive` and `status`, for example from the lock files running
    conversations hold or how recently a file changed, and leave `pid` at 0 if they
    can't find the process.
    """

    agent: str  # the adapter's id, e.g. "claude"
    agent_name: str  # for people, e.g. "Claude Code"
    session_id: str
    pid: int  # 0 if the agent doesn't record it
    cwd: str
    status: Status
    raw_status: str  # what the agent itself reported, or what the adapter inferred
    alive: bool  # the agent's process is (as far as the adapter can tell) still running
    started_at: float
    status_since: float
    name: str = ""
    entrypoint: str = ""  # how it was started, if not from a terminal (e.g. an IDE)
    version: str = ""  # the agent's version
    # A newer version of the agent is installed than the one this session runs, so
    # restarting it would update it: the newer version ("2.1.341"), "newer" if the
    # adapter can't tell which, "" if none or unknown.
    update: str = ""
    title: str = ""
    waiting_for: WaitReason | None = None  # set when `status` is WAITING and the reason is known
    # started in the agent's read-only mode (Codex's read-only sandbox, agy's plan mode),
    # as caseback ask, a and H start them: a restart brings it back the same way
    # in its agent's read-only mode (plan mode, a read-only sandbox): it asks before changing
    # anything
    read_only: bool = False
    activity: Activity | None = None

    @property
    def key(self) -> str:
        """Unique across agents, stable across refreshes."""
        return f"{self.agent}:{self.session_id or self.pid}"

    @property
    def label(self) -> str:
        return self.title or self.name or self.session_id[:8] or f"pid {self.pid}"


@dataclass(frozen=True)
class ModelOption:
    """A model a new session can be started on."""

    id: str  # what the agent is given: "opus", "gpt-6.2-sol"
    label: str = ""  # for people, if not the id
    detail: str = ""  # a few words about it


@dataclass(frozen=True)
class Conversation:
    """A past session that can be picked up again."""

    agent: str
    session_id: str
    title: str
    cwd: str
    last_active: float  # epoch seconds

    @property
    def key(self) -> str:
        """The same key the session has while it runs."""
        return f"{self.agent}:{self.session_id}"


@dataclass(frozen=True)
class LimitWindow:
    """One usage allowance, such as a plan's 5-hour or weekly limit."""

    label: str  # short, for the header: "5h", "week"
    used_percent: float
    resets_at: float = 0.0  # epoch seconds; 0 if unknown


WINDOW_LENGTH = re.compile(r"(?:^|\s)(\d*)(m|h|d|w|week)$")
UNIT_SECONDS = {"m": 60, "h": 3600, "d": 86400, "w": 7 * 86400, "week": 7 * 86400}
PACE_FROM = 0.1  # how much of a window must have gone before its pace says anything
PACE_USED = 50.0  # how much must be used before a forecast is worth showing
PACE_MARGIN = 0.1  # how far before the reset, as part of the window, running out must be


def window_length(label: str) -> float:
    """A window's length from its label (`5h`, `week`, `gemini 5h`); 0 if it doesn't say."""
    found = WINDOW_LENGTH.search(label)
    if not found:
        return 0.0
    count = int(found[1]) if found[1] else (1 if found[2] == "week" else 0)
    return float(count * UNIT_SECONDS[found[2]])


# Usage figures older than this say how old they are: an agent reports them only while it
# runs, and within a window usage only goes up, so an old figure flatters it.
STALE_LIMITS = 15 * 60


def runs_out_at(w: LimitWindow, captured_at: float, now: float) -> float:
    """When the window runs out if use goes on at its average pace since the window began,
    if that is well before it resets and half of it is used; else 0. Only from the agent's
    own percentage: how much of the window it has used, against how much of the window had
    gone when it said so."""
    length = window_length(w.label)
    if not length or not w.resets_at or w.resets_at <= now or not 0 < w.used_percent < 100:
        return 0.0
    started = w.resets_at - length
    gone = captured_at - started
    if gone < PACE_FROM * length or w.used_percent < PACE_USED:
        return 0.0
    at = started + gone * 100 / w.used_percent
    return at if now < at < w.resets_at - PACE_MARGIN * length else 0.0


@dataclass(frozen=True)
class UsageLimits:
    """An agent's account-wide usage limits, as last reported."""

    agent: str
    agent_name: str
    captured_at: float
    windows: tuple[LimitWindow, ...]
    # Providers may abbreviate or hide groups in the header. Keep stable labels for alerts.
    alert_windows: tuple[LimitWindow, ...] = ()
    plan: str = ""  # optional subscription label reported with these windows


@dataclass
class Snapshot:
    """Everything the dashboard shows at one moment, from every agent."""

    taken_at: float
    sessions: list[Session] = field(default_factory=list)
    limits: list[UsageLimits] = field(default_factory=list)
    watching: list[str] = field(default_factory=list)  # names of the agents being read
    agent_ids: list[str] = field(default_factory=list)  # their ids, in the same order
    problems: dict[str, str] = field(default_factory=dict)  # agent name -> what went wrong
    unread: list[str] = field(default_factory=list)  # ids of agents whose sessions() failed

    def edit_overlaps(self) -> dict[str, list[str]]:
        """Recent edits to the same absolute path by distinct live sessions.

        Normalize relative paths without consulting the filesystem during rendering.
        """
        editors: dict[str, set[str]] = {}
        for s in self.sessions:
            if not s.alive or s.activity is None:
                continue
            for path, at in s.activity.files.items():
                if not path or not at or not 0 <= self.taken_at - at <= 600:
                    continue
                absolute = Path(s.cwd) / path
                if absolute.is_absolute():
                    editors.setdefault(os.path.normpath(absolute), set()).add(s.key)
        return {path: sorted(keys) for path, keys in editors.items() if len(keys) > 1}

    @property
    def watching_agents(self) -> list[tuple[str, str]]:
        """(id, name) of each agent being read; the id is "" if the snapshot didn't say."""
        ids = (
            self.agent_ids
            if len(self.agent_ids) == len(self.watching)
            else [""] * len(self.watching)
        )
        return list(zip(ids, self.watching, strict=True))


def sort_sessions(sessions: list[Session], done: Collection[str] = ()) -> list[Session]:
    """Sessions that need attention first.

    Waiting sessions come first, the longest wait first. Next come the keys in
    `done`: sessions a viewer saw finish but hasn't looked at yet, the longest
    unseen first. Everything else follows by state, newest first.
    """

    def rank(s: Session) -> tuple[int, float]:
        if s.status is Status.WAITING:
            return (0, s.status_since)
        if s.key in done and s.status is Status.IDLE:
            return (1, s.status_since)
        return (2 + STATUS_ORDER[s.status], -s.started_at)

    return sorted(sessions, key=rank)


def matches(session: Session, query: str) -> bool:
    """Whether every word of `query` is in the session's title, folder, agent, status,
    branch, model, last prompt, action or what it waits on (case ignored): the live
    view's `/` filter, and `caseback wait`'s."""
    words = query.lower().split()
    if not words:
        return True
    parts = [
        session.label,
        session.title,
        session.cwd,
        session.agent,
        session.agent_name,
        session.status.value,
    ]
    if session.activity is not None:
        parts += [
            session.activity.git_branch,
            session.activity.model,
            session.activity.last_prompt,
            session.activity.last_action,
            session.activity.waiting_on,
        ]
    haystack = " ".join(parts).lower()
    return all(w in haystack for w in words)
