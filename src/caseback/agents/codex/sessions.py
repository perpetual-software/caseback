"""Turns running `codex` processes and Codex's own files into `Session`s.

- A running conversation holds `thread-writer-locks/<conversation id>.lock` open
  (`caseback.agents.locked`). Usually the `codex` you run holds it; with Codex's
  background server (`codex app-server`) that server does, and the terminal's
  `codex` is matched to its conversation by the id it was resumed with, or by
  folder when only one conversation there could be it.
- The rollout file says what the conversation has done, and whether a turn is under
  way (busy) or over (idle). Sub-agents have rollouts of their own, naming their
  parent; the process running a session holds their locks too.
- `session_index.jsonl` has the names Codex gives conversations.

A call waiting for your approval isn't written down until you answer, so a session
waiting for you shows as busy, with the call it is on.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from caseback.agents import locked
from caseback.agents.base import AgentOptions
from caseback.agents.codex.rollout import Meta, Rollout, read_meta
from caseback.agents.io import parse_timestamp
from caseback.agents.locked import Found, Process
from caseback.model import Conversation, LimitWindow, Session, Status, WaitReason

AGENT_ID = "codex"
AGENT_NAME = "Codex CLI"
COMMAND = "codex"
CONVERSATION_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
# `codex <subcommand>` does one job and exits, or serves others; `resume` and `fork`
# open a session, and anything else is a prompt to start one with
SUBCOMMANDS = frozenset({
    "exec", "e", "review", "login", "logout", "mcp", "mcp-server", "app-server", "app",
    "remote-control", "exec-server", "update", "doctor", "completion", "features", "sandbox",
    "debug", "queue", "archive", "unarchive", "delete", "migrate-rollouts", "migrate-nfs-db",
    "plugin", "apply", "a", "cloud", "agents", "responses-api-proxy", "tcp-tunnel",
    "git-credential", "execpolicy", "stdio-to-uds", "help",
})  # fmt: skip
ONE_OFF_FLAGS = frozenset({"-V", "--version", "-h", "--help"})
INTERACTIVE_SOURCES = frozenset({"cli", "vscode", ""})  # not `codex exec`, not sub-agents
EXITED_WINDOW_SECONDS = 24 * 3600
MAX_EXITED = 20
FIND_AGAIN_SECONDS = 10  # how often to look again for a rollout not written yet
LIMIT_FILES = 5  # how many of the newest rollouts to look in for the plan's limits
TAIL_BYTES = 256 * 1024

Finder = Callable[[Path], Found]


def is_session(argv: list[str]) -> bool:
    if ONE_OFF_FLAGS & set(argv):
        return False
    return len(argv) < 2 or argv[1].startswith("-") or argv[1] not in SUBCOMMANDS


def is_server(argv: list[str]) -> bool:
    """Codex's background server, which can hold the conversations of several sessions."""
    return len(argv) > 1 and argv[1] == "app-server"


def find(lock_dir: Path) -> Found:
    return locked.find(
        lock_dir, command=COMMAND, is_session=is_session, run=locked.run_command, hosts=is_server
    )


def rollout_files(root: Path) -> list[Path]:
    """Every rollout, newest first by when it began (their names start with that)."""
    out: list[Path] = []
    for day in _newest_first(root / "sessions", 3):
        try:
            out += sorted(day.glob("rollout-*.jsonl"), reverse=True)
        except OSError:
            continue
    return out


def by_last_activity(root: Path) -> list[tuple[float, Path]]:
    """Every rollout with when it last changed, most recent first: a conversation begun
    long ago and picked up again today belongs near the top."""
    out: list[tuple[float, Path]] = []
    for path in rollout_files(root):
        try:
            out.append((path.stat().st_mtime, path))
        except OSError:
            continue
    return sorted(out, key=lambda found: -found[0])


def _newest_first(folder: Path, depth: int) -> list[Path]:
    """The folders `depth` levels down (YYYY/MM/DD), newest first."""
    level = [folder]
    for _ in range(depth):
        nxt: list[Path] = []
        for f in level:
            try:
                nxt += sorted((d for d in f.iterdir() if d.is_dir()), reverse=True)
            except OSError:
                continue
        level = nxt
    return level


class Names:
    """The names Codex gives conversations, from `session_index.jsonl`, re-read on change."""

    def __init__(self, root: Path) -> None:
        self.path = root / "session_index.jsonl"
        self._stamp: tuple[int, int] = (0, 0)
        self._names: dict[str, str] = {}

    def get(self) -> dict[str, str]:
        try:
            st = self.path.stat()
        except OSError:
            return {}
        stamp = (st.st_mtime_ns, st.st_size)
        if stamp != self._stamp:
            names: dict[str, str] = {}
            try:
                lines = self.path.read_bytes().splitlines()
            except OSError:
                return self._names
            for raw in lines:  # later lines rename
                try:
                    d = json.loads(raw)
                except (json.JSONDecodeError, UnicodeDecodeError):
                    continue
                if isinstance(d, dict) and isinstance(d.get("id"), str):
                    name = d.get("thread_name")
                    if isinstance(name, str) and name.strip():
                        names[d["id"]] = " ".join(name.split())
            self._stamp, self._names = stamp, names
        return self._names


@dataclass
class _Found:
    path: Path | None
    looked_at: float


class SessionReader:
    def __init__(
        self, root: Path, find: Finder = find, options: AgentOptions | None = None
    ) -> None:
        self.root = root
        self.find = find
        self.options = options or AgentOptions()
        self.names = Names(root)
        self._paths: dict[str, _Found] = {}  # conversation -> its rollout, once found
        self._rollouts: dict[str, Rollout] = {}
        self._since: dict[str, tuple[Status, float]] = {}  # key -> (status, since)
        self._started: dict[int, float] = {}  # pid -> when it started, as first worked out
        self.limits: tuple[tuple[LimitWindow, ...], float] = ((), 0.0)  # newest seen, and when
        self._limit_files: dict[
            Path, tuple[tuple[int, int], tuple[tuple[LimitWindow, ...], float]]
        ] = {}

    # ── files ────────────────────────────────────────────────────────────────
    def rollout_path(self, cid: str, now: float) -> Path | None:
        """Where conversation `cid` is written; None until it has been (first message)."""
        known = self._paths.get(cid)
        if known is not None and (known.path or now - known.looked_at < FIND_AGAIN_SECONDS):
            return known.path
        found = next(iter(sorted(self.root.glob(f"sessions/*/*/*/rollout-*-{cid}.jsonl"))), None)
        self._paths[cid] = _Found(found, now)
        return found

    def rollout(self, cid: str, now: float) -> Rollout | None:
        path = self.rollout_path(cid, now)
        if path is None:
            return None
        r = self._rollouts.get(cid)
        if r is None or r.path != path:
            r = self._rollouts[cid] = Rollout(path)
        r.update(now)
        if r.limits and r.limits_at >= self.limits[1]:
            self.limits = (r.limits, r.limits_at)
        return r

    # ── sessions ─────────────────────────────────────────────────────────────
    def sessions(self, now: float) -> list[Session]:
        found = self.find(self.root / "thread-writer-locks")
        running = [self._steady(p) for p in found.sessions]
        self._started = {p.pid: p.started_at for p in running}
        claimed = self._claim(running, found.hosts, now)
        used: set[str] = set()
        out = [self._session(p, claimed.get(p.pid, ()), used, now) for p in running]
        if self.options.include_exited:
            out += self._exited({s.session_id for s in out}, used, now)
        self._rollouts = {k: v for k, v in self._rollouts.items() if k in used}
        self._since = {k: v for k, v in self._since.items() if k in {s.key for s in out}}
        return out

    def _steady(self, p: Process) -> Process:
        """`ps` gives whole seconds: keep the first start worked out for a pid."""
        first = self._started.get(p.pid)
        if first is not None and abs(first - p.started_at) < 2:
            return Process(p.pid, first, p.cwd, p.conversation_id, p.argv, p.held)
        return p

    def _claim(
        self, running: list[Process], hosts: list[Process], now: float
    ) -> dict[int, tuple[str, ...]]:
        """Each session's conversations: those it holds, or else one its server holds."""
        out = {p.pid: p.held for p in running if p.held}
        served = [c for h in hosts for c in h.held if CONVERSATION_ID.fullmatch(c)]
        if not served:
            return out
        taken = {c for held in out.values() for c in held}
        free = [c for c in served if c not in taken]
        waiting = [p for p in running if not p.held]
        forked_from: dict[int, str] = {}
        for p in list(waiting):
            named = next((a for a in p.argv[2:] if CONVERSATION_ID.fullmatch(a)), "")
            verb = p.argv[1] if len(p.argv) > 2 else ""
            if verb == "resume" and named in free:  # `codex resume <id>` says which
                out[p.pid] = (named,)
                free.remove(named)
                waiting.remove(p)
            elif verb == "fork":  # `codex fork <id>` makes a new conversation from <id>
                forked_from[p.pid] = named
        roots = {c: m for c in free if (m := self._meta(c, now)) and not m.parent}
        for p in waiting:  # otherwise, the only one in its folder
            here = [
                c for c, m in roots.items()
                if p.cwd and m.cwd == p.cwd and c != forked_from.get(p.pid)
            ]  # fmt: skip
            if len(here) == 1 and sum(1 for q in waiting if q.cwd == p.cwd) == 1:
                out[p.pid] = (here[0],)
        return out

    def _meta(self, cid: str, now: float) -> Meta | None:
        path = self.rollout_path(cid, now)
        return read_meta(path) if path else None

    def _session(self, p: Process, held: tuple[str, ...], used: set[str], now: float) -> Session:
        rollouts = {
            c: r for c in held if CONVERSATION_ID.fullmatch(c) and (r := self.rollout(c, now))
        }
        roots = [
            c for c, r in rollouts.items()
            if not r.meta.parent and r.meta.source in INTERACTIVE_SOURCES
        ]  # fmt: skip
        cid = roots[0] if roots else next((c for c in held if CONVERSATION_ID.fullmatch(c)), "")
        root = rollouts.get(cid)
        used.update(rollouts)
        session = Session(
            agent=AGENT_ID,
            agent_name=AGENT_NAME,
            session_id=cid,
            pid=p.pid,
            cwd=(root.meta.cwd if root else "") or p.cwd,
            status=Status.NEW,
            raw_status="",
            alive=True,
            started_at=p.started_at,
            status_since=p.started_at,
            version=root.meta.version if root else "",
            title=self.names.get().get(cid, "") or (root.title if root else ""),
        )
        if root is not None:
            session.activity = a = root.activity
            helpers = [r for c, r in rollouts.items() if c != cid and r.turn_open]
            a.agents_running = len(helpers)
            a.background_agents = 0 if root.turn_open else len(helpers)
            busy = root.turn_open or bool(helpers)
            session.status = Status.BUSY if busy else Status.IDLE
            session.raw_status = "turn under way" if root.turn_open else "idle"
            if not root.turn_open and helpers:
                a.waiting_on = helpers[-1].waiting_call
            # a call that asked to leave the sandbox waits for your approval until its
            # output is written; a sub-agent's call can wait for you too
            asking = next((r for r in [root, *helpers] if r.asking), None)
            if asking is not None:
                session.status, session.waiting_for = Status.WAITING, WaitReason.PERMISSION
                by = "" if asking is root else "sub-agent · "
                a.waiting_on = by + asking.asking
        session.status_since = self._status_since(session, root, now)
        return session

    def _exited(self, running: set[str], used: set[str], now: float) -> list[Session]:
        out: list[Session] = []
        for modified, path in by_last_activity(self.root):
            if len(out) >= MAX_EXITED or modified < now - EXITED_WINDOW_SECONDS:
                break
            meta = read_meta(path)
            cid = meta.conversation_id
            if not cid or cid in running or meta.parent or meta.source not in INTERACTIVE_SOURCES:
                continue
            r = self.rollout(cid, now)
            used.add(cid)
            title = self.names.get().get(cid, "") or (r.title if r else "")
            out.append(
                Session(
                    agent=AGENT_ID,
                    agent_name=AGENT_NAME,
                    session_id=cid,
                    pid=0,
                    cwd=meta.cwd,
                    status=Status.EXITED,
                    raw_status="exited",
                    alive=False,
                    started_at=meta.started_at or modified,
                    status_since=modified,
                    version=meta.version,
                    title=title,
                    activity=r.activity if r else None,
                )
            )
        return out

    def _status_since(self, s: Session, r: Rollout | None, now: float) -> float:
        """When the session entered its state: from its rollout at first, then as seen."""
        before = self._since.get(s.key)
        if before is not None and before[0] is s.status:
            return before[1]
        if before is None and r is not None:
            since = (r.turn_started if r.turn_open else r.turn_ended) or s.started_at
        else:
            since = now if before is not None else s.started_at
        self._since[s.key] = (s.status, since)
        return since

    def newest_limits(self, now: float) -> tuple[tuple[LimitWindow, ...], float]:
        """The plan's limits from the newest rollout that has them, when no session runs.

        Only the end of each file is read: Codex writes them with every reply.
        """
        for _, path in by_last_activity(self.root)[:LIMIT_FILES]:
            try:
                stat = path.stat()
            except OSError:
                continue
            cached = self._limit_files.get(path)
            if cached is None or cached[0] != (stat.st_mtime_ns, stat.st_size):
                cached = ((stat.st_mtime_ns, stat.st_size), _limits_at_end(path))
                self._limit_files[path] = cached
            if cached[1][0]:
                return cached[1]
        return (), 0.0

    # ── past conversations ───────────────────────────────────────────────────
    def recent(self, limit: int) -> list[Conversation]:
        names = self.names.get()
        out: list[Conversation] = []
        for modified, path in by_last_activity(self.root):
            if len(out) >= limit:
                break
            meta = read_meta(path)
            if (
                not CONVERSATION_ID.fullmatch(meta.conversation_id)
                or meta.parent
                or meta.source not in INTERACTIVE_SOURCES
                or not meta.cwd
            ):
                continue
            title = names.get(meta.conversation_id) or _first_prompt(path) or "(untitled)"
            out.append(Conversation(AGENT_ID, meta.conversation_id, title, meta.cwd, modified))
        return sorted(out, key=lambda c: -c.last_active)


def _limits_at_end(path: Path) -> tuple[tuple[LimitWindow, ...], float]:
    """The last usage limits written in a rollout, reading only its last part."""
    try:
        with path.open("rb") as fh:
            fh.seek(0, 2)
            size = fh.tell()
            fh.seek(max(size - TAIL_BYTES, 0))
            lines = fh.read().splitlines()
    except OSError:
        return (), 0.0
    for raw in reversed(lines):
        if b'"rate_limits"' not in raw:
            continue
        try:
            d = json.loads(raw)
        except (json.JSONDecodeError, UnicodeDecodeError):
            continue
        payload = d.get("payload") if isinstance(d, dict) else None
        if not isinstance(payload, dict) or not isinstance(payload.get("rate_limits"), dict):
            continue
        r = Rollout(path)
        r._limits(payload["rate_limits"], parse_timestamp(d.get("timestamp")))
        if r.limits:
            return r.limits, r.limits_at
    return (), 0.0


def _first_prompt(path: Path) -> str:
    """The first thing you asked, for a conversation Codex hasn't named."""
    r = Rollout(path)
    r.update(time.time())
    return r.title
