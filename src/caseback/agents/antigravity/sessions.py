"""Turns running `agy` processes and agy's own records into `Session`s.

- `processes.find` says which sessions run, where, and in which conversation.
- `conversation_summaries.db` gives each conversation's title and state: running
  (busy), idle, or idle with something it started still running (watching).
- The transcript gives what it has done; for a call with no result yet, the
  conversation's database says whether it waits for you.
"""

from __future__ import annotations

import re
from collections import Counter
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
        self._transcripts: dict[str, Transcript] = {}
        self._since: dict[str, tuple[Status, float]] = {}  # key -> (status, since)
        # conversation -> (its files' sizes and times, whether it waits for you)
        self._waiting: dict[str, tuple[tuple[int, ...], bool]] = {}

    def sessions(self, now: float) -> list[Session]:
        running = self.find(self.root / "presence")
        if not running:
            self._transcripts, self._since, self._waiting = {}, {}, {}
            return []
        known = store.summaries(self.root) if any(p.conversation_id for p in running) else {}
        helpers = Counter(  # sub-agents still working, by the conversation that started them
            s.parent for s in known.values() if s.parent and s.status == store.RUNNING
        )
        out = [self._session(p, known.get(p.conversation_id), helpers, now) for p in running]
        live = {s.session_id for s in out}
        self._transcripts = {k: v for k, v in self._transcripts.items() if k in live}
        self._waiting = {k: v for k, v in self._waiting.items() if k in live}
        self._since = {k: v for k, v in self._since.items() if k in {s.key for s in out}}
        return out

    def _session(
        self, p: Process, summary: store.Summary | None, helpers: Counter[str], now: float
    ) -> Session:
        cid = p.conversation_id if CONVERSATION_ID.fullmatch(p.conversation_id) else ""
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
            transcript = self._transcripts.get(cid)
            if transcript is None:
                transcript = self._transcripts[cid] = Transcript(transcript_path(self.root, cid))
            transcript.update(now)
            session.activity = a = transcript.activity
            a.agents_running = helpers[cid]
            a.background_agents = helpers[cid] if session.status is not Status.BUSY else 0
            if a.background_agents:
                # the turn is over but its sub-agents are still working, and agy carries on
                # when they report back
                session.status = Status.BUSY
            tool = transcript.waiting_tool
            if session.status is Status.BUSY and tool and self._waits(cid):
                session.status = Status.WAITING
                question = tool == QUESTION_TOOL
                session.waiting_for = WaitReason.QUESTION if question else WaitReason.PERMISSION
            elif session.activity:
                session.activity.waiting_on = ""
        session.status_since = self._status_since(session, summary, now)
        return session

    def _waits(self, cid: str) -> bool:
        """Whether the conversation's newest step waits for you; read again only on change."""
        db = self.root / "conversations" / f"{cid}.db"
        stamp: list[int] = []
        for path in (db, db.with_name(db.name + "-wal")):
            try:
                st = path.stat()
                stamp += [st.st_mtime_ns, st.st_size]
            except OSError:
                stamp += [0, 0]
        cached = self._waiting.get(cid)
        if cached is not None and cached[0] == tuple(stamp):
            return cached[1]
        waits = store.newest_step_status(self.root, cid) == store.STEP_WAITING
        self._waiting[cid] = (tuple(stamp), waits)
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
