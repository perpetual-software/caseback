"""Reads Claude Code's session files.

Claude Code keeps one small JSON file per running process in
`~/.claude/sessions/<pid>.json` (pid, session id, working directory, status)
and the conversation itself in `~/.claude/projects/<encoded cwd>/<session>.jsonl`.
Both are read, never written. The `*.key` files beside the session JSON hold
credentials and are never opened.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable
from pathlib import Path

from caseback.agents.base import AgentOptions
from caseback.agents.claude.transcript import Transcript
from caseback.agents.process import pid_alive
from caseback.model import Session, Status

AGENT_ID = "claude"
AGENT_NAME = "Claude Code"

# The Claude desktop app runs its chats as Claude Code processes too. They stay
# alive while the app is open, so they are hidden unless asked for.
DESKTOP_ENTRYPOINTS = frozenset({"claude-desktop"})

_KNOWN_STATUS = {"busy": Status.BUSY, "idle": Status.IDLE, "waiting": Status.WAITING}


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
        self._seen: set[Path] = set()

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
        return out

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
        alive = self.is_alive(pid)
        if not alive and not self.options.include_exited:
            return None

        raw_status = str(d.get("status") or "")
        started = _ms(d.get("startedAt"))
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
        if transcript is not None:
            transcript.update(now)
            session.activity = transcript.activity
            session.title = transcript.display_title
            # idle with a tool call still unanswered is, in practice, a permission prompt
            if session.status is Status.IDLE and transcript.activity.waiting_on:
                session.status = Status.WAITING
        elif alive and session.status is Status.OTHER and not raw_status:
            # no transcript and no status: at the resume picker, or nothing typed yet
            session.status = Status.NEW
        return session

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


def _ms(value: object) -> float:
    """Claude Code stores times as epoch milliseconds."""
    try:
        return float(value or 0) / 1000  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0
