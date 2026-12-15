"""Opt-in local message history and discovery for coding agents."""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING

from caseback.agents.io import cache_path, lock_file, read_json
from caseback.ui.text import clean

if TYPE_CHECKING:
    from caseback.send import SendResult

MAX_ENTRIES = 50
PREVIEW = 500


def install_skill() -> list[Path]:
    """Only called by an explicit install. Never replace another skill."""
    name = Path("caseback-send") / "SKILL.md"
    source = (Path(__file__).parent / "skills" / name).read_bytes()
    claude = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude").expanduser()
    paths = [root / "skills" / name for root in (Path.home() / ".agents", claude)]
    for path in paths:
        if path.is_symlink() or (path.exists() and path.read_bytes() != source):
            raise FileExistsError(f"leaving existing skill untouched at {path}")
    for path in paths:
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("xb") as out:
                out.write(source)
    return paths


def history_path() -> Path:
    return cache_path("send", "history.json")


_ACTIVE = re.compile(r"active-([0-9a-f]{6})-([0-9a-f]{64})-([0-9a-f]{64})-.+\.lock")
_STALE_LOCK_SECONDS = 10.0


def _digest(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


@contextlib.contextmanager
def active_send(tag: str, sender: str, target: str) -> Iterator[None]:
    """Advertise a wait across processes. The kernel releases the lock even on SIGKILL."""
    folder = history_path().parent
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    prefix = f"active-{tag}-{_digest(sender)}-{_digest(target)}-"
    with tempfile.NamedTemporaryFile(dir=folder, prefix=prefix, suffix=".lock") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _sweep_stale_lock(path: Path, now: float) -> None:
    """Remove an unlocked leftover `active-*.lock` from a crashed/SIGKILLed sender."""
    with contextlib.suppress(OSError):
        if now - path.stat().st_mtime < _STALE_LOCK_SECONDS:
            return
        with path.open("rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            path.unlink(missing_ok=True)


def _active() -> Iterator[tuple[str, str, str]]:
    now = time.time()
    for path in history_path().parent.glob("active-*.lock"):
        match = _ACTIVE.fullmatch(path.name)
        if not match:
            continue
        locked = False
        try:
            with path.open("rb") as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
                except BlockingIOError:
                    locked = True
        except FileNotFoundError:
            continue  # the other sender finished while we were looking
        if locked:
            yield match[1], match[2], match[3]
        else:
            _sweep_stale_lock(path, now)


def circular_wait(sender: str, target: str) -> bool:
    """Would waiting for target lead back to sender, even through other sessions?"""
    edges: dict[str, set[str]] = {}
    for _, source, dest in _active():
        edges.setdefault(source, set()).add(dest)
    origin = _digest(sender)
    pending = [_digest(target)]
    seen: set[str] = set()
    while pending:
        key = pending.pop()
        if key == origin:
            return True
        if key not in seen:
            seen.add(key)
            pending.extend(edges.get(key, ()))
    return False


def history() -> list[dict[str, str]]:
    data = read_json(history_path())
    if not isinstance(data, list):
        return []
    fields = ("time", "id", "sender", "session_key", "title", "message", "status", "response")
    rows = [
        {k: clean(row[k]) for k in fields}
        for row in data[:MAX_ENTRIES]
        if isinstance(row, dict) and all(isinstance(row.get(k), str) for k in fields)
    ]
    pending = [r for r in rows if r["status"] in ("queued", "awaiting_reply")]
    if pending:
        with contextlib.suppress(OSError):
            live = {(tag, target) for tag, _, target in _active()}
            for row in pending:
                if (row["id"], _digest(row["session_key"])) not in live:
                    row["status"] = (
                        "interrupted" if row["status"] == "queued" else "reply_interrupted"
                    )
    return rows


def _preview(text: str) -> str:
    line = " ".join(clean(text).split())
    return line if len(line) <= PREVIEW else line[: PREVIEW - 1] + "…"


def remember(result: SendResult, body: str, sender: str, *, status: str = "") -> None:
    """Keep metadata for queues. Only confirmed deliveries get a message preview."""
    session = result.session
    if session is None:
        return
    path = history_path()
    row = {
        "time": time.strftime("%Y-%m-%d %H:%M:%S"),
        "id": result.message_id,
        "sender": _preview(sender),
        "session_key": session.key,
        "title": _preview(session.label),
        "message": _preview(body),
        "status": status or result.status,
        "response": _preview(result.response),
    }
    # A full disk should never make a caller retry a delivered message.
    with contextlib.suppress(OSError), lock_file(path):
        rows = history()
        previous = next(
            (
                entry
                for entry in rows
                if entry["id"] == result.message_id
                and entry["session_key"] == session.key
                and entry["sender"] == row["sender"]
            ),
            None,
        )
        if result.status in ("queued", "sent") and previous is None:
            rows.insert(0, row)
        elif previous is not None:
            previous.update(status=row["status"], message=row["message"], response=row["response"])
        else:
            return  # history was cleared or this entry aged out while waiting
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
            tmp = Path(out.name)
            try:
                out.write(json.dumps(rows[:MAX_ENTRIES]).encode())
                out.close()
                tmp.replace(path)
            finally:
                tmp.unlink(missing_ok=True)


def summary(row: dict[str, str]) -> str:
    status = {"sent": "delivered", "done": "replied"}.get(
        row["status"], row["status"].replace("_", " ")
    )
    return f"{row['time']}  {status}  {row['sender']} → {row['title']} ({row['session_key']})"
