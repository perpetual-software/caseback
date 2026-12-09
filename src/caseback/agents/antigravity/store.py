"""Reads Antigravity CLI's SQLite databases without touching them.

Opening a SQLite database, even read-only, writes beside it: SQLite creates the
`-wal` and `-shm` files if they are missing and records readers in `-shm`. So
caseback copies the database and its write-ahead log to a private temporary
folder and reads the copy, only when it has changed since the last read. A
conversation's database is copied only while it may be waiting for you, and
not at all past `MAX_COPY_BYTES`.
"""

from __future__ import annotations

import json
import shutil
import tempfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

MAX_COPY_BYTES = 64 * 1024 * 1024
MAX_SUMMARY_COPY_BYTES = 256 * 1024 * 1024

# what agy calls its states (Antigravity CLI 1.5.27)
RUNNING = "CASCADE_RUN_STATUS_RUNNING"
IDLE = "CASCADE_RUN_STATUS_IDLE"
STEP_WAITING = 9  # a step waiting for the user: a permission prompt or a question


@dataclass(frozen=True)
class Summary:
    """One conversation, as agy lists it."""

    conversation_id: str
    title: str
    status: str
    not_fully_idle: bool  # the turn is over but something it started is still running
    cwd: str
    modified: float  # epoch seconds
    nested: bool  # a sub-agent's conversation, not one you started
    parent: str = ""  # for a sub-agent, the conversation that started it
    agent_name: str = ""  # for a sub-agent, what kind it is, such as "research"
    killed: bool = False


def stamp(db: Path) -> tuple[int, ...]:
    """Sizes and change times of a database and its log: equal stamps, same contents."""
    out: list[int] = []
    for path in (db, db.with_name(db.name + "-wal")):
        try:
            st = path.stat()
            out += [st.st_mtime_ns, st.st_size]
        except OSError:
            out += [0, 0]
    return tuple(out)


def query(
    db: Path, sql: str, args: tuple[Any, ...] = (), max_bytes: int = MAX_COPY_BYTES
) -> list[tuple[Any, ...]] | None:
    """Rows from a private copy of `db`, or None if it couldn't be read."""
    import sqlite3  # noqa: PLC0415 (only needed when agy is in use)

    wal = db.with_name(db.name + "-wal")
    try:
        size = db.stat().st_size + (wal.stat().st_size if wal.exists() else 0)
        if size > max_bytes:
            return None
        with tempfile.TemporaryDirectory(prefix="caseback-") as tmp:
            copy = Path(tmp) / "copy.db"
            shutil.copyfile(db, copy)
            if wal.exists():
                shutil.copyfile(wal, Path(tmp) / "copy.db-wal")
            connection = sqlite3.connect(copy)
            try:
                return connection.execute(sql, args).fetchall()
            finally:
                connection.close()
    except (OSError, sqlite3.Error):
        return None


def try_summaries(root: Path) -> dict[str, Summary] | None:
    """Every conversation agy knows, by id, or None if the database couldn't be read."""
    rows = query(
        root / "conversation_summaries.db",
        "SELECT conversation_id, title, status, not_fully_idle, workspace_uris,"
        " last_modified_time, parent_conversation_id, nesting_depth, agent_name, killed"
        " FROM conversation_summaries",
        max_bytes=MAX_SUMMARY_COPY_BYTES,
    )
    if rows is None:
        return None
    out = {}
    for cid, title, status, busy, uris, modified, parent, depth, kind, killed in rows:
        if not isinstance(cid, str) or not cid:
            continue
        out[cid] = Summary(
            conversation_id=cid,
            title=str(title or ""),
            status=str(status or ""),
            not_fully_idle=bool(busy),
            cwd=_first_folder(uris),
            modified=_time(modified),
            nested=bool(parent) or bool(depth),
            parent=str(parent or ""),
            agent_name=str(kind or ""),
            killed=bool(killed),
        )
    return out


def summaries(root: Path) -> dict[str, Summary]:
    """Every conversation agy knows, by id (empty dict if unavailable)."""
    return try_summaries(root) or {}


def newest_step_status(root: Path, conversation_id: str) -> int | None:
    """The status of the conversation's newest step; STEP_WAITING means it waits for you."""
    rows = query(
        root / "conversations" / f"{conversation_id}.db",
        "SELECT status FROM steps ORDER BY idx DESC LIMIT 1",
    )
    if rows and isinstance(rows[0][0], int):
        return int(rows[0][0])
    return None


def _first_folder(uris: object) -> str:
    """`["file:///Users/me/repo"]` -> `/Users/me/repo`."""
    try:
        found = json.loads(str(uris or "[]"))
    except ValueError:
        return ""
    for uri in found if isinstance(found, list) else []:
        parsed = urlparse(str(uri))
        if parsed.scheme == "file" and parsed.path:
            return unquote(parsed.path)
    return ""


def _time(value: object) -> float:
    """agy's `2026-12-09 12:17:52.522429+00:00` as epoch seconds."""
    try:
        return datetime.fromisoformat(str(value)).timestamp()
    except ValueError:
        return 0.0
