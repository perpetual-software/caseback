"""Finds an agent's running sessions by the lock file each one holds open.

Some agents (Antigravity CLI, Codex CLI) record no process per session. Instead a
running session holds a lock on a file named after its conversation, which stays
behind after the session ends: so only a file some process has open counts, never
one that merely exists. caseback never takes these locks itself, as the agent would
then think its conversation was already open elsewhere.

Only interactive sessions count: the agent's program with a terminal, not a one-off
command. On Linux the answers come from `/proc`; elsewhere from one `lsof` call,
made only when the agent is running.
"""

from __future__ import annotations

import subprocess
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from caseback.agents.process import elapsed

Run = Callable[[Sequence[str]], str]
IsSession = Callable[[list[str]], bool]  # argv -> an interactive session, not a one-off


@dataclass(frozen=True)
class Process:
    pid: int
    started_at: float  # epoch seconds
    cwd: str
    conversation_id: str  # the first lock it holds; "" if none (yet)
    argv: tuple[str, ...] = ()
    held: tuple[str, ...] = ()  # every lock it holds (a session's sub-agents may have theirs)
    parent: int = 0  # the process that started it
    # its open files could be read (lsof, /proc); if not, no lock means nothing: it may
    # hold one unseen, so its conversation is unknown, never "none yet"
    read: bool = True


def run_command(args: Sequence[str]) -> str:
    try:
        return subprocess.run(
            list(args), capture_output=True, text=True, errors="replace", timeout=5, check=False
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


@dataclass(frozen=True)
class Found:
    sessions: list[Process]  # interactive sessions, oldest first
    hosts: list[Process]  # the agent's other processes that hold a lock (a background server)


def find(
    lock_dir: Path,
    *,
    command: str,
    is_session: IsSession,
    run: Run,
    proc: Path = Path("/proc"),
    hosts: IsSession | None = None,
) -> Found:
    """The agent's running sessions, and the processes `hosts` picks that hold locks too."""
    now = time.time()
    found: dict[int, tuple[int, float, list[str]]] = {}  # pid -> (parent, started at, argv)
    one_offs: set[int] = set()  # the agent's processes that aren't sessions
    for line in run(["ps", "-axo", "pid=,ppid=,tty=,etime=,args="]).splitlines():
        parts = line.split(None, 4)
        if len(parts) < 5:
            continue
        argv = parts[4].split()
        if not argv or Path(argv[0]).name != command:
            continue
        try:
            pid, parent, started = int(parts[0]), int(parts[1]), now - elapsed(parts[3])
        except ValueError:
            continue
        found[pid] = (parent, started, argv)
        if parts[2].strip("?-") == "" or not is_session(argv):  # no terminal, or a one-off
            one_offs.add(pid)
    # an agent's own helper processes have an agent parent; only the session itself counts
    pids = sorted(
        pid for pid, (parent, _, _) in found.items() if parent not in found and pid not in one_offs
    )
    host_pids = sorted(pid for pid in one_offs if hosts is not None and hosts(found[pid][2]))
    if not pids and not host_pids:
        return Found([], [])
    looked = pids + host_pids
    if proc.is_dir():
        where = {pid: _from_proc(proc / str(pid), lock_dir) for pid in looked}
    else:
        where = _from_lsof(looked, lock_dir, run)

    def process(pid: int) -> Process:
        cwd, held = where.get(pid, ("", ()))
        first = held[0] if held else ""
        parent, started, argv = found[pid]
        return Process(pid, started, cwd, first, tuple(argv), held, parent, read=bool(cwd))

    sessions = sorted((process(pid) for pid in pids), key=lambda p: p.started_at)
    return Found(sessions, [process(pid) for pid in host_pids])


def _conversation(path: str, lock_dir: Path) -> str:
    p = Path(path)
    if p.suffix != ".lock" or p.parent.name != lock_dir.name:
        return ""
    if p.parent == lock_dir or p.parent.resolve() == lock_dir.resolve():
        return p.stem
    return ""


def _from_proc(folder: Path, lock_dir: Path) -> tuple[str, tuple[str, ...]]:
    """The process's folder, and the conversations it holds locks for."""
    try:
        cwd = str((folder / "cwd").readlink())
    except OSError:
        cwd = ""
    held: list[str] = []
    try:
        for fd in (folder / "fd").iterdir():
            try:
                conversation = _conversation(str(fd.readlink()), lock_dir)
            except OSError:
                continue
            if conversation and conversation not in held:
                held.append(conversation)
    except OSError:
        pass
    return cwd, tuple(held)


def _from_lsof(pids: list[int], lock_dir: Path, run: Run) -> dict[int, tuple[str, tuple[str, ...]]]:
    pid, fd = 0, ""
    cwd: dict[int, str] = {}
    held: dict[int, list[str]] = {}
    listing = run(["lsof", "-a", "-p", ",".join(map(str, pids)), "-d", "cwd,0-9999", "-Fpfn"])
    for line in listing.splitlines():
        tag, value = line[:1], line[1:]
        if tag == "p":
            pid = int(value) if value.isdigit() else 0
        elif tag == "f":
            fd = value
        elif tag == "n" and pid:
            if fd == "cwd":
                cwd[pid] = value
            elif (conversation := _conversation(value, lock_dir)) and conversation not in held.get(
                pid, []
            ):
                held.setdefault(pid, []).append(conversation)
    return {p: (cwd.get(p, ""), tuple(held.get(p, []))) for p in pids}
