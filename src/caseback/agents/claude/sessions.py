"""Reads Claude Code's session files.

Claude Code keeps one small JSON file per running process in
`~/.claude/sessions/<pid>.json` (pid, session id, working directory, status)
and the conversation itself in `~/.claude/projects/<encoded cwd>/<session>.jsonl`.
Both are read, never written. The `*.key` files beside the session JSON hold
credentials and are never opened.

The session file matched what `claude agents --json` prints when we compared
them (Claude Code 2.1.340), which Claude Code documents as the way to read
session state from outside: `status` is busy, idle, waiting, or shell (its turn is
over but a command it started still runs: caseback's watching), and
`waitingFor` says why. While a permission prompt or a question is open, the
transcript doesn't have the call yet; a plan to approve is already there.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable
from pathlib import Path

from caseback.agents.base import AgentOptions
from caseback.agents.claude import promptcache, windows
from caseback.agents.claude.subagents import SubAgents
from caseback.agents.claude.transcript import PLAN_TOOL, QUESTION_TOOL, Transcript, plan_title
from caseback.agents.process import pid_alive, start_time
from caseback.model import Session, Status, WaitReason

RECHECK_SECONDS = 60  # how long an answer to "is this pid still the session's?" is trusted
# A process started this long after the session says it did has a reused pid. Wide, so a
# clock stepped forward (NTP) isn't taken for one; a pid is seldom reused that soon.
REUSED_AFTER_SECONDS = 60

AGENT_ID = "claude"
AGENT_NAME = "Claude Code"

# The Claude desktop app runs its chats as Claude Code processes too. They stay
# alive while the app is open, so they are hidden unless asked for.
DESKTOP_ENTRYPOINTS = frozenset({"claude-desktop"})

_KNOWN_STATUS = {
    "busy": Status.BUSY,
    "idle": Status.IDLE,
    "waiting": Status.WAITING,
    # the turn has ended with a background command or monitor still running; Claude
    # carries on when it reports (seen in Claude Code 2.1.340)
    "shell": Status.WATCHING,
}
# Claude Code's `waitingFor` values; anything else is shown as plain "needs you"
_WAITING_FOR = {
    "permission prompt": WaitReason.PERMISSION,
    "sandbox request": WaitReason.PERMISSION,
    "worker request": WaitReason.PERMISSION,
    "input needed": WaitReason.QUESTION,
}
_TOOL_REASON = {QUESTION_TOOL: WaitReason.QUESTION, PLAN_TOOL: WaitReason.PLAN}


def config_dir() -> Path:
    """Where Claude Code keeps its state: `$CLAUDE_CONFIG_DIR`, else `~/.claude`."""
    configured = os.environ.get("CLAUDE_CONFIG_DIR")
    return Path(configured).expanduser() if configured else Path.home() / ".claude"


def encode_cwd(cwd: str) -> str:
    """Claude Code's project folder name for a working directory."""
    return re.sub(r"[^A-Za-z0-9]", "-", cwd)


class SessionReader:
    """Turns `<root>/sessions/*.json` and their transcripts into `Session`s."""

    def __init__(
        self,
        root: Path,
        options: AgentOptions,
        is_alive: Callable[[int], bool] = pid_alive,
    ) -> None:
        self.root = root
        self.options = options
        self.is_alive = is_alive
        self._transcripts: dict[Path, Transcript] = {}
        self._subagents: dict[Path, SubAgents] = {}
        self._seen: set[Path] = set()
        # (pid, started) -> whether that pid is still the process the file is about; a
        # process's start never changes, so each is asked once
        # (pid, startedAt) -> (its process, when checked): a "no" is for good, a pid once
        # reused stays so; a "yes" is checked again, as the process can end and its pid go on
        self._same: dict[tuple[int, float], tuple[bool, float]] = {}

    @property
    def sessions_dir(self) -> Path:
        return self.root / "sessions"

    @property
    def projects_dir(self) -> Path:
        return self.root / "projects"

    def sessions(self, now: float) -> list[Session]:
        out: list[Session] = []
        try:
            files = sorted(self.sessions_dir.glob("*.json"))  # *.key files deliberately skipped
        except OSError:
            return out
        self._seen = set()
        for path in files:
            session = self._read_session(path, now)
            if session is not None:
                out.append(session)
        # forget transcripts of sessions that have gone, so a long run does not grow
        self._transcripts = {p: t for p, t in self._transcripts.items() if p in self._seen}
        self._subagents = {p: a for p, a in self._subagents.items() if p in self._seen}
        return out

    def _still_its_process(self, pid: int, started: float, now: float) -> bool:
        """False if `pid` now belongs to a process started after the session: the file was
        left by a crash or a reboot, and its pid reused. (A process started before the
        session said it started can't be a reuse, so it isn't questioned: a resumed or
        cleared conversation may say so later.)"""
        if pid <= 0 or not started:
            return True  # nothing to check by: as before
        key = (pid, started)
        known = self._same.get(key)
        # either answer is checked again after a while: a clock set right meanwhile
        # mustn't hide a session for good
        if known is not None and abs(now - known[1]) < RECHECK_SECONDS:
            return known[0]
        begun = start_time(pid)
        ours = begun is None or begun - started <= REUSED_AFTER_SECONDS
        self._same.pop(key, None)
        self._same[key] = (ours, now)
        while len(self._same) > 256:
            del self._same[next(iter(self._same))]
        return ours

    def _read_session(self, path: Path, now: float) -> Session | None:
        try:
            d = json.loads(path.read_text())
        except (OSError, ValueError):
            return None
        if not isinstance(d, dict):
            return None
        entrypoint = str(d.get("entrypoint") or "")
        if entrypoint in DESKTOP_ENTRYPOINTS and not self.options.include_desktop:
            return None
        try:
            pid = int(d.get("pid") or 0)
        except (TypeError, ValueError):
            pid = 0
        started = _ms(d.get("startedAt"))
        # a file left by a session that crashed, or the machine going down, names a pid
        # another process may have by now
        alive = self.is_alive(pid) and self._still_its_process(pid, started, now)
        if not alive and not self.options.include_exited:
            return None

        raw_status = str(d.get("status") or "")
        session = Session(
            agent=AGENT_ID,
            agent_name=AGENT_NAME,
            session_id=str(d.get("sessionId") or ""),
            pid=pid,
            cwd=str(d.get("cwd") or ""),
            status=_KNOWN_STATUS.get(raw_status, Status.OTHER) if alive else Status.EXITED,
            raw_status=raw_status,
            alive=alive,
            started_at=started,
            # a session that has not reported a status yet has been in it since it started
            status_since=_ms(d.get("statusUpdatedAt")) or _ms(d.get("updatedAt")) or started,
            name=str(d.get("name") or ""),
            entrypoint=entrypoint,
            version=str(d.get("version") or ""),
        )

        transcript = self._transcript(session)
        tool = plan = ""
        if transcript is not None:
            transcript.update(now, process_started=started)
            session.activity = activity = transcript.activity
            activity.context_window = windows.load(session.session_id)  # 0: not told
            activity.compacts_at = windows.compacts_at(session.session_id)
            activity.cache_expires_at = promptcache.expires_at(session.session_id)
            subagents = self._subagents_of(transcript)
            activity.subagents = subagents.running(
                transcript.running_agents, transcript.background_calls
            )
            # one whose meta says it has finished isn't running, whatever the transcript
            # missed (a report back that didn't name its call)
            finished = subagents.finished
            activity.agents_running -= len(finished)
            activity.background_agents -= len(finished & transcript.background_calls)
            session.title = transcript.display_title
            session.read_only = activity.permission_mode == "plan"  # as it is now: it can leave
            tool = transcript.waiting_tool
            if activity.permission_mode == "plan" and not tool:
                plan = transcript.drafted_plan
            if session.status is Status.IDLE:
                if tool:
                    # older versions report "idle" at a permission prompt
                    session.status = Status.WAITING
                elif activity.background_agents:
                    # the turn has ended but its background agents are still working,
                    # and Claude carries on when they report back
                    session.status = Status.BUSY
        elif alive and session.status is Status.OTHER and not raw_status:
            # no transcript and no status: at the resume picker, or nothing typed yet
            session.status = Status.NEW
        if session.status is Status.WAITING:
            session.waiting_for = _wait_reason(str(d.get("waitingFor") or ""), tool)
            if session.activity and session.waiting_for is not _reason_of_tool(tool):
                session.activity.waiting_on = ""  # the unanswered call is not what it waits on
            if plan and session.activity and session.waiting_for is WaitReason.PERMISSION:
                # plan mode asking to go ahead with the plan it has just written: Claude
                # Code records that call (ExitPlanMode) only once it's answered
                session.waiting_for = WaitReason.PLAN
                session.activity.waiting_on = plan_title(plan)
                session.activity.set_response(plan, session.activity.last_written)
        return session

    def _subagents_of(self, transcript: Transcript) -> SubAgents:
        """Its sub-agents' folder: `<transcript without .jsonl>/subagents`."""
        found = self._subagents.get(transcript.path)
        if found is None:
            folder = transcript.path.with_suffix("") / "subagents"
            found = self._subagents[transcript.path] = SubAgents(folder)
        return found

    def _transcript(self, session: Session) -> Transcript | None:
        if not session.session_id:
            return None
        path = self.projects_dir / encode_cwd(session.cwd) / f"{session.session_id}.jsonl"
        if not path.is_file():
            # the session may have changed directory since it started
            hits = sorted(self.projects_dir.glob(f"*/{session.session_id}.jsonl"))
            if not hits:
                return None
            path = hits[0]
        self._seen.add(path)
        transcript = self._transcripts.get(path)
        if transcript is None:
            transcript = self._transcripts[path] = Transcript(path)
        return transcript


def _reason_of_tool(tool: str) -> WaitReason | None:
    if not tool:
        return None
    return _TOOL_REASON.get(tool, WaitReason.PERMISSION)


def _wait_reason(waiting_for: str, tool: str) -> WaitReason:
    """Why a session waits: a plan beats what Claude reports, which beats the open call."""
    by_tool = _reason_of_tool(tool)
    if by_tool is WaitReason.PLAN:
        return by_tool
    return _WAITING_FOR.get(waiting_for) or by_tool or WaitReason.INPUT


def _ms(value: object) -> float:
    """Claude Code stores times as epoch milliseconds."""
    try:
        return float(value or 0) / 1000  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0
