"""Private project boards. Only a verified Team Lead can change or launch tasks.

A task can depend only on existing tasks. IDs increase and edges are immutable,
so insertion order is a topological order. A new Lead can resume the same board
without inheriting the previous Lead's permissions, slots or approvals.
"""

from __future__ import annotations

import math
import os
import sqlite3
import time
from collections.abc import Iterator, Sequence
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from caseback import config, learning, teams
from caseback.agents.base import clean_prompt, prompt_too_large
from caseback.agents.process import pid_alive
from caseback.model import Snapshot
from caseback.ui.tmux import TEAM_ID, Tmux


class BoardError(Exception):
    def __init__(self, code: str, reason: str):
        self.code = code
        super().__init__(reason)


@dataclass(frozen=True)
class Attempt:
    team_id: str
    member_id: str
    state: str
    started_at: float
    reason: str = ""


@dataclass
class Task:
    id: int
    prompt: str
    role: str
    read_only: bool
    worktree: bool
    cancelled: bool
    after: list[int] = field(default_factory=list)
    blocked_by: list[int] = field(default_factory=list)
    attempts: list[Attempt] = field(default_factory=list)

    @property
    def state(self) -> str:
        if self.cancelled:
            return "cancelled"
        if self.attempts:
            return self.attempts[-1].state
        return "blocked" if self.blocked_by else "ready"

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "state": self.state}

    def check_launch(self, retry: bool) -> None:
        if self.state == "blocked":
            raise BoardError("blocked", f"task {self.id} is waiting for {self.blocked_by}")
        if self.state != ("failed" if retry else "ready"):
            raise BoardError("invalid_state", f"task {self.id} is {self.state}")


def board_path(folder: str) -> Path:
    root = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    if not root.is_absolute():
        root = Path.home() / ".local/state"
    project = learning.digest(str(Path(folder).resolve()))
    return root / "caseback" / "boards" / project / "tasks.sqlite3"


_SCHEMA = (
    """CREATE TABLE tasks(id INTEGER PRIMARY KEY, prompt TEXT NOT NULL, role TEXT NOT NULL,
       read_only INTEGER NOT NULL, worktree INTEGER NOT NULL, cancelled INTEGER DEFAULT 0)""",
    """CREATE TABLE dependencies(task INTEGER, prerequisite INTEGER,
       PRIMARY KEY(task, prerequisite), CHECK(prerequisite < task))""",
    """CREATE TABLE attempts(id INTEGER PRIMARY KEY, task INTEGER, team TEXT, member TEXT,
       state TEXT, started REAL, reason TEXT DEFAULT '', UNIQUE(team, member))""",
)


@contextmanager
def _connect(path: Path, *, write: bool = False) -> Iterator[sqlite3.Connection]:
    if path.is_symlink() or path.parent.is_symlink():
        raise BoardError("invalid_board", "refusing a linked task board")
    if write:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.touch(mode=0o600, exist_ok=True)
    mode = "rw" if write else "ro"
    with closing(sqlite3.connect(f"{path.as_uri()}?mode={mode}", uri=True, timeout=1)) as db, db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version == 0 and write and not db.execute("SELECT 1 FROM sqlite_master").fetchone():
            for statement in _SCHEMA:
                db.execute(statement)
            db.execute("PRAGMA user_version=1")
        elif version != 1:
            raise BoardError("invalid_board", "unsupported task board version")
        yield db


def _read(db: sqlite3.Connection) -> dict[int, Task]:
    tasks: dict[int, Task] = {}
    for i, prompt, role, ro, tree, cancelled in db.execute(
        "SELECT id,prompt,role,read_only,worktree,cancelled FROM tasks ORDER BY id"
    ):
        if (
            not isinstance(i, int)
            or i < 1
            or not isinstance(prompt, str)
            or not isinstance(role, str)
            or not config.ROLE_NAME.fullmatch(role)
            or any(flag not in (0, 1) for flag in (ro, tree, cancelled))
        ):
            raise BoardError("invalid_board", "invalid task record")
        tasks[i] = Task(i, prompt, role, bool(ro), bool(tree), bool(cancelled))
    for i, team, member, state, started, reason in db.execute(
        "SELECT task,team,member,state,started,reason FROM attempts ORDER BY id"
    ):
        if (
            i not in tasks
            or not isinstance(team, str)
            or not TEAM_ID.fullmatch(team)
            or not isinstance(member, str)
            or not teams.MEMBER_ID.fullmatch(member)
            or state not in ("running", "done", "failed")
            or not isinstance(started, (int, float))
            or not math.isfinite(started)
            or not isinstance(reason, str)
        ):
            raise BoardError("invalid_board", "invalid task attempt")
        tasks[i].attempts.append(Attempt(team, member, state, started, reason))
    for i, dep in db.execute(
        "SELECT task,prerequisite FROM dependencies ORDER BY task,prerequisite"
    ):
        if i not in tasks or dep not in tasks or dep >= i:
            raise BoardError("invalid_board", "invalid task dependency")
        tasks[i].after.append(dep)
        if tasks[dep].state != "done":
            tasks[i].blocked_by.append(dep)
    return tasks


def read(path: Path) -> dict[int, Task]:
    # A rolled-back first insert can leave an empty file before SQLite has
    # committed its schema. Treat it like a board that hasn't been created yet.
    if not path.exists() or path.stat().st_size == 0:
        return {}
    with _connect(path) as db:
        return _read(db)


def get(board: dict[int, Task], task_id: int) -> Task:
    if task_id not in board:
        raise BoardError("unknown_task", f"unknown task {task_id}")
    return board[task_id]


def add(
    path: Path, prompt: str, *, role: str, read_only: bool, worktree: bool, after: Sequence[int]
) -> Task:
    prompt = clean_prompt(prompt)
    if not prompt or prompt_too_large(prompt):
        raise BoardError("invalid_prompt", "task prompt is empty or too large")
    with _connect(path, write=True) as db:
        board = _read(db)
        for dep in after:
            if get(board, dep).cancelled:
                raise BoardError("cancelled", f"prerequisite {dep} was cancelled")
        cur = db.execute(
            "INSERT INTO tasks(prompt,role,read_only,worktree) VALUES (?,?,?,?)",
            (prompt, role, read_only, worktree),
        )
        task_id = cur.lastrowid
        assert task_id is not None
        db.executemany(
            "INSERT INTO dependencies VALUES (?,?)", [(task_id, dep) for dep in set(after)]
        )
        return _read(db)[task_id]


def cancel(path: Path, task_id: int) -> Task:
    with _connect(path, write=True) as db:
        board = _read(db)
        task = get(board, task_id)
        if task.state not in ("ready", "blocked", "failed"):
            raise BoardError("invalid_state", f"task {task_id} is {task.state}")
        if any(task_id in t.after and not t.cancelled for t in board.values()):
            raise BoardError("has_dependents", "cancel the dependent tasks first")
        db.execute("UPDATE tasks SET cancelled=1 WHERE id=?", (task_id,))
        task.cancelled = True
        return task


def claim(path: Path, task: Task, team_id: str, member_id: str) -> None:
    """Bind the reservation before approval. A racing Lead must release its slot."""
    with _connect(path, write=True) as db:
        current = get(_read(db), task.id)
        if task != current:
            raise BoardError("task_changed", f"task {task.id} changed, check the board again")
        current.check_launch(retry=bool(current.attempts))
        db.execute(
            "INSERT INTO attempts(task,team,member,state,started) VALUES (?,?,?,'running',?)",
            (task.id, team_id, member_id, time.time()),
        )


def finish(path: Path, team_id: str, member_id: str, *, done: bool, reason: str = "") -> None:
    with _connect(path, write=True) as db:
        db.execute(
            """UPDATE attempts SET state=?,reason=?
               WHERE team=? AND member=? AND state='running'""",
            ("done" if done else "failed", reason, team_id, member_id),
        )


def handback(path: Path, task: Task) -> dict[str, str] | None:
    """Look up the last attempt in its original team without copying replies to the board."""
    if not task.attempts:
        return None
    attempt = task.attempts[-1]
    team = teams.load_team(attempt.team_id)
    if not team or team.team_id != attempt.team_id or board_path(team.project_cwd) != path:
        return None
    member = team.member(attempt.member_id)
    if not member:
        return None
    return {
        "agent": member.agent,
        "worktree_path": member.worktree_path,
        "branch": member.branch,
        "base_commit": member.base_commit,
        "response": member.final_reply if task.state == member.status == "done" else "",
    }


def refresh(path: Path, snap: Snapshot, tmux: Tmux) -> dict[int, Task]:
    """Reconcile live work outside database transactions, including previous Leads."""
    board = read(path)
    active = [t.attempts[-1] for t in board.values() if t.state == "running"]
    if not active:
        return board
    server = tmux.server_id()
    for attempt in active:
        team = teams.load_team(attempt.team_id)
        member = team.member(attempt.member_id) if team else None
        if (
            not team
            or not member
            or team.team_id != attempt.team_id
            or board_path(team.project_cwd) != path
        ):
            # Lost state is ambiguous. Never automatically replay a launch.
            reason = "missing team record, check for surviving work before retrying"
        elif member.status in ("reserved", "launching"):
            if member.expires_at <= 0 or member.expires_at > time.time():
                continue
            reason = "launch reservation expired, check for surviving work before retrying"
        elif member.status == "running" and team.lead.server and server != team.lead.server:
            # Another server could reuse this pane ID. Never poll its pane or
            # replay a task there while the recorded process may still be alive.
            if not server or pid_alive(member.root_pid):
                continue
            reason = "previous tmux server and teammate are gone"
        else:
            if member.status == "running":
                teams.sync_member(team, member, snap, tmux)
            if member.status == "done":
                if member.final_reply:
                    finish(path, team.team_id, member.member_id, done=True)
                    continue
                reason = "no verified reply for completed task"
            elif member.status in ("failed", "cancelled"):
                reason = member.error or f"launch {member.status}"
            else:
                continue
        finish(path, attempt.team_id, attempt.member_id, done=False, reason=reason)
    return read(path)
