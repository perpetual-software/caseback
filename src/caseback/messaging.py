"""Opt-in local message history and discovery for coding agents."""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
import time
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


def history() -> list[dict[str, str]]:
    data = read_json(history_path())
    if not isinstance(data, list):
        return []
    fields = ("time", "id", "sender", "session_key", "title", "message", "status", "response")
    return [
        {k: clean(row[k]) for k in fields}
        for row in data[:MAX_ENTRIES]
        if isinstance(row, dict) and all(isinstance(row.get(k), str) for k in fields)
    ]


def _preview(text: str) -> str:
    line = " ".join(clean(text).split())
    return line if len(line) <= PREVIEW else line[: PREVIEW - 1] + "…"


def remember(result: SendResult, body: str, sender: str) -> None:
    """Store confirmed messages and update their replies under a cross-process lock."""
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
        "status": result.status if result.status in ("sent", "done") else f"reply_{result.status}",
        "response": _preview(result.response),
    }
    # A full disk should never make a caller retry a delivered message.
    with contextlib.suppress(OSError), lock_file(path):
        rows = history()
        if result.status == "sent":
            rows.insert(0, row)
        else:
            for entry in rows:
                if entry["id"] == result.message_id and entry["session_key"] == session.key:
                    entry.update(status=row["status"], response=row["response"])
                    break
            else:
                return
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
            tmp = Path(out.name)
            try:
                out.write(json.dumps(rows[:MAX_ENTRIES]).encode())
                out.close()
                tmp.replace(path)
            finally:
                tmp.unlink(missing_ok=True)


def summary(row: dict[str, str]) -> str:
    return (
        f"{row['time']}  {row['status']}  {row['sender']} → {row['title']} ({row['session_key']})"
    )
