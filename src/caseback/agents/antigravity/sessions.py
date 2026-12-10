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
from dataclasses import replace
from pathlib import Path

from caseback.agents.antigravity import processes, store
from caseback.agents.antigravity.processes import Process
from caseback.agents.antigravity.transcript import QUESTION_TOOL, Transcript
from caseback.agents.base import AgentOptions
from caseback.model import Session, Status, WaitReason

AGENT_ID = "antigravity"
AGENT_NAME = "Antigravity CLI"
CONVERSATION_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
EXITED_WINDOW_SECONDS = 24 * 3600
MAX_EXITED = 20

Finder = Callable[[Path], list[Process]]


def transcript_path(root: Path, conversation_id: str) -> Path:
    return root / "brain" / conversation_id / ".system_generated" / "logs" / "transcript_full.jsonl"


class SessionReader:
    def __init__(
        self,
        root: Path,
        find: Finder = processes.find,
        options: AgentOptions | None = None,
    ) -> None:
        self.root = root
        self.find = find
        self.options = options or AgentOptions()
        self._summaries: tuple[tuple[int, ...], dict[str, store.Summary]] = ((), {})
        self._transcripts: dict[str, Transcript] = {}  # conversation -> its transcript
        self._since: dict[str, tuple[Status, float]] = {}  # key -> (status, since)
        # conversation -> (its database's stamp, whether it waits for you)
        self._waiting: dict[str, tuple[tuple[int, ...], bool]] = {}
        self._started: dict[int, float] = {}  # pid -> when it started, as first worked out

    def summaries(self) -> dict[str, store.Summary]:
        """agy's conversation list, read again only when it has changed.

        If a copy races an active SQLite checkpoint, keep the last good cache
        instead of blanking titles and statuses for one tick.
        """
        db = self.root / "conversation_summaries.db"
        now = store.stamp(db)
        if now != self._summaries[0]:
            fresh = store.try_summaries(self.root)
            if fresh is not None:
                self._summaries = (now, fresh)
        return self._summaries[1]

    def _steady(self, p: processes.Process) -> processes.Process:
        """`ps` gives whole seconds, so a start time worked out from it moves by up to a
        second each look. Keep the first one, unless the pid now names another process."""
        first = self._started.get(p.pid)
        if first is not None and abs(first - p.started_at) < 2:
            return replace(p, started_at=first)
        return p

    def sessions(self, now: float) -> list[Session]:
        running = [self._steady(p) for p in self.find(self.root / "presence")]
        self._started = {p.pid: p.started_at for p in running}
        need_summaries = self.options.include_exited or any(p.conversation_id for p in running)
        known = self.summaries() if need_summaries else {}
        if not running and not self.options.include_exited:
            self._transcripts, self._since, self._waiting = {}, {}, {}
            return []
        used: set[str] = set()
        out = [self._session(p, known, used, now) for p in running]
        if self.options.include_exited and known:
            active_cids = {s.session_id for s in out if s.session_id}
            out.extend(self._exited_sessions(known, active_cids, used, now))
        self._transcripts = {k: v for k, v in self._transcripts.items() if k in used}
        self._waiting = {k: v for k, v in self._waiting.items() if k in used}
        self._since = {k: v for k, v in self._since.items() if k in {s.key for s in out}}
        return out

    def _exited_sessions(
        self,
        known: dict[str, store.Summary],
        active_cids: set[str],
        used: set[str],
        now: float,
    ) -> list[Session]:
        cutoff = now - EXITED_WINDOW_SECONDS
        candidates = [
            s
            for s in known.values()
            if not s.nested
            and s.conversation_id not in active_cids
            and CONVERSATION_ID.fullmatch(s.conversation_id)
            and s.modified >= cutoff
        ]
        candidates.sort(key=lambda s: -s.modified)
        out: list[Session] = []
        for summary in candidates[:MAX_EXITED]:
            cid = summary.conversation_id
            used.add(cid)
            transcript = self._transcript(cid, now)
            out.append(
                Session(
                    agent=AGENT_ID,
                    agent_name=AGENT_NAME,
                    session_id=cid,
                    pid=0,
                    cwd=summary.cwd,
                    status=Status.EXITED,
                    raw_status=summary.status,
                    alive=False,
                    started_at=summary.modified,
                    status_since=summary.modified,
                    title=summary.title,
                    activity=transcript.activity,
                )
            )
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
            read_only=processes.read_only(p.argv),
            title=summary.title if summary else "",
        )
        if not cid and not p.read:  # it may hold a conversation's lock that couldn't be seen
            session.status, session.raw_status = Status.OTHER, "conversation not known yet"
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
            session.activity = a = replace(transcript.activity, subagents=[])
            a.waiting_on = ""
            # sub-agents count only while their parent still waits on something: a row
            # left at "running" by a session that was stopped can't keep it busy
            helpers = []
            if summary is not None and (summary.status == store.RUNNING or summary.not_fully_idle):
                helpers = [
                    s for s in known.values()
                    if s.parent == cid and s.status == store.RUNNING and not s.killed
                    and CONVERSATION_ID.fullmatch(s.conversation_id)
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
                    used.add(helper.conversation_id)
                    label = helper.agent_name or "sub-agent"
                    sub = self._transcript(helper.conversation_id, now)
                    activity = sub.activity
                    a.subagents.append(
                        activity.as_subagent(
                            helper.conversation_id,
                            kind=helper.agent_name,
                            description=activity.last_prompt or helper.title,
                            started_at=activity.last_prompt_at,
                            background=bool(a.background_agents),
                        )
                    )
                    if session.waiting_for is None:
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
