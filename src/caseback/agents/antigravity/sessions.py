"""Turns running `agy` processes and agy's own records into `Session`s.

- `processes.find` says which sessions run, where, and in which conversation.
- `conversation_summaries.db` gives each conversation's title and state: running
  (busy), idle, or idle with something it started still running (watching).
  Sub-agents have conversations of their own there, each with its parent.
- The transcript gives what it has done. For a call with no result yet, the
  conversation's database says whether it waits for you; a sub-agent's call can
  wait for you too, and then its session does.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path

from caseback.agents.antigravity import processes, store
from caseback.agents.antigravity.processes import Process
from caseback.agents.antigravity.transcript import QUESTION_TOOL, Transcript
from caseback.model import Session, Status, WaitReason

AGENT_ID = "antigravity"
AGENT_NAME = "Antigravity CLI"
CONVERSATION_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")

Finder = Callable[[Path], list[Process]]


def transcript_path(root: Path, conversation_id: str) -> Path:
    return root / "brain" / conversation_id / ".system_generated" / "logs" / "transcript_full.jsonl"


class SessionReader:
    def __init__(self, root: Path, find: Finder = processes.find) -> None:
        self.root = root
        self.find = find
        self._summaries: tuple[tuple[int, ...], dict[str, store.Summary]] = ((), {})
        self._transcripts: dict[str, Transcript] = {}  # conversation -> its transcript
        self._since: dict[str, tuple[Status, float]] = {}  # key -> (status, since)
        # conversation -> (its database's stamp, whether it waits for you)
        self._waiting: dict[str, tuple[tuple[int, ...], bool]] = {}

    def summaries(self) -> dict[str, store.Summary]:
        """agy's conversation list, read again only when it has changed."""
        db = self.root / "conversation_summaries.db"
        now = store.stamp(db)
        if now != self._summaries[0]:
            self._summaries = (now, store.summaries(self.root))
        return self._summaries[1]

    def sessions(self, now: float) -> list[Session]:
        running = self.find(self.root / "presence")
        if not running:
            self._transcripts, self._since, self._waiting = {}, {}, {}
            return []
        known = self.summaries() if any(p.conversation_id for p in running) else {}
        used: set[str] = set()
        out = [self._session(p, known, used, now) for p in running]
        self._transcripts = {k: v for k, v in self._transcripts.items() if k in used}
        self._waiting = {k: v for k, v in self._waiting.items() if k in used}
        self._since = {k: v for k, v in self._since.items() if k in {s.key for s in out}}
        return out

    def _session(
        self, p: Process, known: dict[str, store.Summary], used: set[str], now: float
    ) -> Session:
        cid = p.conversation_id if CONVERSATION_ID.fullmatch(p.conversation_id) else ""
        summary = known.get(cid)
        session = Session(
            agent=AGENT_ID,
            agent_name=AGENT_NAME,
            session_id=cid,
            pid=p.pid,
            cwd=(summary.cwd if summary else "") or p.cwd,
            status=Status.NEW,
            raw_status="",
            alive=True,
            started_at=p.started_at,
            status_since=p.started_at,
            title=summary.title if summary else "",
        )
        if cid and summary is not None:
            session.raw_status = summary.status
            if summary.status == store.RUNNING:
                session.status = Status.BUSY
            elif summary.status == store.IDLE:
                session.status = Status.WATCHING if summary.not_fully_idle else Status.IDLE
            else:
                session.status = Status.OTHER
        if cid:
            used.add(cid)
            transcript = self._transcript(cid, now)
            session.activity = a = transcript.activity
            a.waiting_on = ""
            # sub-agents count only while their parent still waits on something: a row
            # left at "running" by a session that was stopped can't keep it busy
            helpers = []
            if summary is not None and (summary.status == store.RUNNING or summary.not_fully_idle):
                helpers = [
                    s for s in known.values()
                    if s.parent == cid and s.status == store.RUNNING and not s.killed
                ]  # fmt: skip
            a.agents_running = len(helpers)
            a.background_agents = len(helpers) if session.status is not Status.BUSY else 0
            if a.background_agents:
                # the turn is over but its sub-agents are still working, and agy carries
                # on when they report back
                session.status = Status.BUSY
            if session.status is Status.BUSY:
                self._waiting_for(session, cid, transcript, "")
                for helper in helpers:
                    if session.waiting_for is not None:
                        break
                    used.add(helper.conversation_id)
                    label = helper.agent_name or "sub-agent"
                    sub = self._transcript(helper.conversation_id, now)
                    self._waiting_for(session, helper.conversation_id, sub, f"{label} · ")
        session.status_since = self._status_since(session, summary, now)
        return session

    def _transcript(self, cid: str, now: float) -> Transcript:
        transcript = self._transcripts.get(cid)
        if transcript is None:
            transcript = self._transcripts[cid] = Transcript(transcript_path(self.root, cid))
        transcript.update(now)
        return transcript

    def _waiting_for(self, session: Session, cid: str, transcript: Transcript, by: str) -> None:
        """Mark `session` waiting if conversation `cid` has a call waiting for you."""
        tool = transcript.waiting_tool
        if not tool or not self._waits(cid):
            return
        session.status = Status.WAITING
        session.waiting_for = (
            WaitReason.QUESTION if tool == QUESTION_TOOL else WaitReason.PERMISSION
        )
        if session.activity is not None:
            session.activity.waiting_on = by + transcript.waiting_call

    def _waits(self, cid: str) -> bool:
        """Whether the conversation's newest step waits for you; read again only on change."""
        db = self.root / "conversations" / f"{cid}.db"
        stamp = store.stamp(db)
        cached = self._waiting.get(cid)
        if cached is not None and cached[0] == stamp:
            return cached[1]
        waits = store.newest_step_status(self.root, cid) == store.STEP_WAITING
        self._waiting[cid] = (stamp, waits)
        return waits

    def _status_since(self, s: Session, summary: store.Summary | None, now: float) -> float:
        """When the session entered its state: agy's last change at first, then as seen."""
        before = self._since.get(s.key)
        if before is not None and before[0] is s.status:
            return before[1]
        first = (summary.modified if summary else 0.0) or s.started_at
        since = first if before is None else now
        self._since[s.key] = (s.status, since)
        return since
