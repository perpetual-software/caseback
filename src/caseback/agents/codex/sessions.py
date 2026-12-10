"""Turns running `codex` processes and Codex's own files into `Session`s.

- A running conversation holds `thread-writer-locks/<conversation id>.lock` open
  (`caseback.agents.locked`). Either the `codex` you run holds it, or Codex's
  background server (`codex app-server`) does. A server the session started itself,
  holding one conversation, holds that session's; otherwise the terminal's `codex` is
  matched by the id it was resumed with, or guessed from its folder when only one
  conversation there could be it. How sure caseback is (`Known`) decides whether R
  may restart it.
- The rollout file says what the conversation has done, and whether a turn is under
  way (busy) or over (idle). Sub-agents have rollouts of their own, naming their
  parent; the process running a session holds their locks too.
- `session_index.jsonl` has the names Codex gives conversations.

A call waiting for your approval isn't written down until you answer. A call asking to
leave the sandbox, with nothing written after it but token counts, is taken to be
waiting for you (`Rollout.asking`): a guess, which an approved call Codex waits on
quietly can look like too.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from enum import StrEnum
from pathlib import Path

from caseback.agents import locked
from caseback.agents.base import AgentOptions
from caseback.agents.codex.rollout import (
    COMPRESSED,
    READ_ERRORS,
    Meta,
    Rollout,
    is_compressed,
    open_rollout,
    read_meta,
    reads_compressed,
)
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
# options that take a value (`-m gpt`), so that the value isn't taken for a subcommand
VALUE_OPTIONS = frozenset({
    "-c", "--config", "--enable", "--disable", "--remote", "--remote-auth-token-env", "--env",
    "-i", "--image", "-m", "--model", "--local-provider", "-p", "--profile", "-s", "--sandbox",
    "-C", "--cd", "--add-dir", "-a", "--ask-for-approval", "--listen",
})  # fmt: skip
# options after which the conversation's folder, or the server holding it, isn't the
# process's own: it can't be matched by folder
ELSEWHERE_OPTIONS = frozenset({"-C", "--cd", "--worktree", "--remote"})
OPENS_SESSION = frozenset({"", "resume", "fork"})
LISTING_SECONDS = 5  # how long a listing of every rollout is reused
INTERACTIVE_SOURCES = frozenset({"cli", "vscode", ""})  # not `codex exec`, not sub-agents
EXITED_WINDOW_SECONDS = 24 * 3600
MAX_EXITED = 20
FIND_AGAIN_SECONDS = 10  # how often to look again for a rollout not written yet
LIMIT_FILES = 5  # how many of the newest rollouts to look in for the plan's limits
TAIL_BYTES = 256 * 1024
FIRST_PROMPT_LINES = 2000  # how far into a compressed rollout to look for the first prompt

Finder = Callable[[Path], Found]


@dataclass(frozen=True)
class Invocation:
    """What a `codex` command line asks for."""

    verb: str = ""  # its subcommand; "" for `codex`, perhaps with a prompt
    target: str = ""  # the first argument after the subcommand: `resume <id>`'s id
    elsewhere: bool = False  # its folder, or the server it uses, isn't the process's
    remote: bool = False  # it uses another server (--remote): nothing here is its own
    one_off: bool = False  # --help, --version
    read_only: bool = False  # started with `--sandbox read-only`


def invocation(argv: list[str] | tuple[str, ...]) -> Invocation:
    verb, target, elsewhere, remote, one_off, read_only = None, "", False, False, False, False
    args = iter(argv[1:])
    for arg in args:
        if arg == "--":
            break  # what follows is a prompt
        if arg.startswith("-") and len(arg) > 1:
            name = arg.split("=", 1)[0]
            one_off = one_off or name in ONE_OFF_FLAGS
            elsewhere = elsewhere or name in ELSEWHERE_OPTIONS
            remote = remote or name == "--remote"
            value = arg.split("=", 1)[1] if "=" in arg else None
            if name in VALUE_OPTIONS and value is None:
                value = next(args, None)
            if name in ("-s", "--sandbox"):
                read_only = value == "read-only"  # the last one given wins
            continue
        if verb is None:
            if arg not in SUBCOMMANDS and arg not in ("resume", "fork"):
                break  # a prompt to start with
            verb = arg
        elif not target:
            target = arg
    return Invocation(verb or "", target, elsewhere, remote, one_off, read_only)


def is_session(argv: list[str]) -> bool:
    found = invocation(argv)
    return not found.one_off and found.verb in OPENS_SESSION


def is_server(argv: list[str]) -> bool:
    """Codex's background server, which can hold the conversations of several sessions."""
    return invocation(argv).verb == "app-server"


def is_root(meta: Meta) -> bool:
    """A conversation you have with Codex, not a sub-agent's or `codex exec`'s."""
    return bool(meta.conversation_id) and not meta.parent and meta.source in INTERACTIVE_SOURCES


def find(lock_dir: Path) -> Found:
    return locked.find(
        lock_dir, command=COMMAND, is_session=is_session, run=locked.run_command, hosts=is_server
    )


def rollout_files(root: Path, *, compressed: bool = False) -> list[Path]:
    """Every rollout, newest first by when it began (their names start with that), and
    with `compressed`, the ones Codex has compressed too, where Python can read them."""
    patterns = ["rollout-*.jsonl"]
    if compressed and reads_compressed():
        patterns.append(f"rollout-*.jsonl{COMPRESSED}")
    out: list[Path] = []
    for day in _newest_first(root / "sessions", 3):
        try:
            out += sorted((p for pattern in patterns for p in day.glob(pattern)), reverse=True)
        except OSError:
            continue
    return out


def by_last_activity(root: Path, *, compressed: bool = False) -> list[tuple[float, Path]]:
    """Every rollout with when it last changed, most recent first: a conversation begun
    long ago and picked up again today belongs near the top."""
    out: list[tuple[float, Path]] = []
    for path in rollout_files(root, compressed=compressed):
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


class Known(StrEnum):
    """How sure caseback is which conversation a session is on."""

    HELD = "held"  # it holds the conversation's lock, or resumed it by id: certain
    GUESSED = "guessed"  # shown, but not certain: never restarted
    FRESH = "fresh"  # a new `codex` that hasn't been asked anything yet
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class Claim:
    conversations: tuple[str, ...]  # its own, and its sub-agents'
    known: Known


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
        self._listing: tuple[float, list[tuple[float, Path]]] = (0.0, [])
        self._unclaimed: list[str] = []  # conversations a server holds for no session here
        self.known: dict[str, Known] = {}  # session key -> how its conversation is known
        self._known: dict[str, Known] = {}

    # ── files ────────────────────────────────────────────────────────────────
    def rollout_path(self, cid: str, now: float) -> Path | None:
        """Where conversation `cid` is written; None until it has been (first message)."""
        known = self._paths.get(cid)
        if known is not None and known.path is not None and known.path.exists():
            return known.path
        if known is not None and known.path is None and now - known.looked_at < FIND_AGAIN_SECONDS:
            return None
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
        mine = {c for claim in claimed.values() for c in claim.conversations}
        self._unclaimed = [c for h in found.hosts for c in h.held if c not in mine]
        self._known = {}
        used: set[str] = set()
        out = [self._session(p, claimed.get(p.pid), used, now) for p in running]
        if self.options.include_exited:
            # a conversation whose lock is held is running, even if not in a session here
            held = {c for p in [*running, *found.hosts] for c in p.held}
            out += self._exited(held | {s.session_id for s in out}, used, now)
        self._rollouts = {k: v for k, v in self._rollouts.items() if k in used}
        self._since = {k: v for k, v in self._since.items() if k in {s.key for s in out}}
        self.known = self._known  # all at once: R may ask while sessions are read
        return out

    def listing(self, now: float) -> list[tuple[float, Path]]:
        """`by_last_activity`, looked at again every few seconds."""
        at, found = self._listing
        if not found or not 0 <= now - at < LISTING_SECONDS:
            self._listing = (now, by_last_activity(self.root))
        return self._listing[1]

    def _steady(self, p: Process) -> Process:
        """`ps` gives whole seconds: keep the first start worked out for a pid."""
        first = self._started.get(p.pid)
        if first is not None and abs(first - p.started_at) < 2:
            return replace(p, started_at=first)
        return p

    def _claim(self, running: list[Process], hosts: list[Process], now: float) -> dict[int, Claim]:
        """Each session's conversations, and how caseback knows they are its own: those
        it holds, or else those its server holds that it resumed by id, or that are the
        only ones in its folder."""
        out = {p.pid: Claim(p.held, Known.HELD) for p in running if p.held}
        served = [c for h in hosts for c in h.held if CONVERSATION_ID.fullmatch(c)]
        waiting = [p for p in running if not p.held]
        if not served:
            return out
        taken = {c for claim in out.values() for c in claim.conversations}
        metas = {c: self._meta(c, now) for c in served if c not in taken}
        free = {c: m for c, m in metas.items() if m is not None and is_root(m)}
        unread = [c for c, m in metas.items() if m is None]  # not written yet: anyone's
        asked = {p.pid: invocation(p.argv) for p in waiting}
        for p in waiting:
            how = asked[p.pid]
            # `codex resume <id>` says which, if it's this machine's server it resumed on
            if how.verb == "resume" and how.target in free and not how.remote:
                out[p.pid] = Claim(self._family(how.target, metas), Known.HELD)
                del free[how.target]
        for p in waiting:  # a server it started itself, serving one conversation, is its own
            mine = [h for h in hosts if h.parent == p.pid and h.held]  # not its helpers
            if p.pid in out or len(mine) != 1 or len(waiting) != 1:
                continue  # another session without a lock of its own could be using it
            ids = [c for c in mine[0].held if CONVERSATION_ID.fullmatch(c) and c not in taken]
            if not ids or any(metas.get(c) is None for c in ids):
                continue  # one not written yet could be anyone's
            roots = [c for c in ids if (m := metas.get(c)) is not None and is_root(m)]
            if len(roots) == 1 and set(ids) <= set(self._family(roots[0], metas)):
                out[p.pid] = Claim(self._family(roots[0], metas), Known.HELD)
                free.pop(roots[0], None)
        for p in waiting:  # otherwise, the only one in its folder; never for a fork, a
            # resume of another, or a session whose folder isn't its own
            how = asked[p.pid]
            if p.pid in out or how.verb or how.elsewhere or not p.cwd:
                continue
            here = [c for c, m in free.items() if m.cwd == p.cwd]
            rivals = [q for q in waiting if q.cwd == p.cwd and q.pid not in out]
            if len(here) == 1 and len(rivals) == 1 and not unread:
                out[p.pid] = Claim(self._family(here[0], metas), Known.GUESSED)
        return out

    def _family(self, root: str, metas: dict[str, Meta | None]) -> tuple[str, ...]:
        """`root` and the conversations its sub-agents (and theirs) hold."""
        family = [root]
        for c in family:  # grows as it goes
            family += [d for d, m in metas.items() if m and m.parent == c and d not in family]
        return tuple(family)

    def _meta(self, cid: str, now: float) -> Meta | None:
        path = self.rollout_path(cid, now)
        return read_meta(path) if path else None

    def _session(self, p: Process, claim: Claim | None, used: set[str], now: float) -> Session:
        held = claim.conversations if claim else ()
        ids = [c for c in held if CONVERSATION_ID.fullmatch(c)]
        rollouts = {c: r for c in ids if (r := self.rollout(c, now))}
        roots = [c for c, r in rollouts.items() if is_root(r.meta)]
        how = invocation(p.argv)
        plain = not how.verb and not how.elsewhere  # `codex`, here, perhaps with a prompt
        if claim and len(roots) == 1 and len(rollouts) == len(ids):
            cid, known = roots[0], claim.known
        elif claim and roots:
            # more than one conversation, or one not written yet (after /new, say): show the
            # one written to last, but as a guess
            cid = max(roots, key=lambda c: _modified(rollouts[c].path))
            known = Known.GUESSED
        elif claim and claim.known is Known.HELD and len(ids) == 1 and not rollouts and plain:
            cid, known = ids[0], Known.FRESH  # a new `codex`: its file comes with your first prompt
        elif not claim and plain and not self._unclaimed and p.read:
            cid, known = "", Known.FRESH  # its server hasn't begun its conversation yet
        else:
            # no conversation of its own read yet (a fork, say), a sub-agent's read before
            # it, or more than one: caseback won't guess which
            cid, known = "", Known.UNKNOWN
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
            # as started (`--sandbox read-only`), or as Codex says it runs (`-c`, a profile)
            read_only=how.read_only or (root is not None and root.sandbox == "read-only"),
        )
        self._known[session.key] = known
        if known is Known.UNKNOWN:
            session.status, session.raw_status = Status.OTHER, "conversation not known yet"
        if root is not None:
            session.activity = a = replace(root.activity, subagents=[])
            family = self._family(cid, {c: r.meta for c, r in rollouts.items()})
            helpers = [rollouts[c] for c in family[1:] if rollouts[c].turn_open]
            for child in helpers:
                child_id = child.meta.conversation_id
                role, task = rollouts[child.meta.parent].spawned.get(child_id, ("", ""))
                a.subagents.append(
                    child.activity.as_subagent(
                        child_id,
                        kind=role,
                        description=task,
                        started_at=child.turn_started,
                        background=not root.turn_open,
                    )
                )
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
        for modified, path in self.listing(now):
            if len(out) >= MAX_EXITED or modified < now - EXITED_WINDOW_SECONDS:
                break
            meta = read_meta(path)
            cid = meta.conversation_id
            if cid in running or not is_root(meta):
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
        for _, path in self.listing(now)[:LIMIT_FILES]:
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
        seen: set[str] = set()  # a rollout being compressed, or back, is briefly both
        for modified, path in by_last_activity(self.root, compressed=True):
            if len(out) >= limit:
                break
            meta = read_meta(path)
            if not CONVERSATION_ID.fullmatch(meta.conversation_id) or not is_root(meta):
                continue
            if meta.conversation_id in seen:
                continue
            seen.add(meta.conversation_id)
            if not meta.cwd:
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
    if not is_compressed(path):
        r.update(time.time())
        return r.title
    try:  # read from the start, only until it's found
        with open_rollout(path) as fh:
            for n, raw in enumerate(fh):
                r.feed([raw])
                if r.title or n >= FIRST_PROMPT_LINES:
                    break
    except READ_ERRORS:
        pass
    return r.title


def _modified(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0
