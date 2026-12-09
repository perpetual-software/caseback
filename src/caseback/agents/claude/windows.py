"""Each Claude Code session's context window size.

Claude Code's transcripts don't say how big the model's context window is (200k or
1M), but its status-line command is told: `context_window.context_window_size`.
`caseback claude statusline` saves it, one small file per session in
`~/.cache/caseback/claude/windows/`, and the adapter reads it from there. Without
the status line, the card guesses as before.
"""

from __future__ import annotations

import contextlib
import os
import re
import time
from pathlib import Path
from typing import Any

from caseback.agents.io import cache_path

SESSION_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
KEEP_SECONDS = 30 * 86400  # a session's file is removed a month after it last changed
SMALLEST, LARGEST = 1_000, 100_000_000  # anything outside this isn't a window size


def folder() -> Path:
    return cache_path("claude", "windows")


def _file(session_id: object) -> Path | None:
    """The session's file; None for anything that isn't a session id (no paths)."""
    if isinstance(session_id, str) and SESSION_ID.fullmatch(session_id):
        return folder() / session_id
    return None


def size_in(data: dict[str, Any]) -> int:
    """The window size in a status-line payload; 0 if it has none."""
    context = data.get("context_window")
    size = context.get("context_window_size") if isinstance(context, dict) else None
    if isinstance(size, bool) or not isinstance(size, int):
        return 0
    return size if SMALLEST <= size <= LARGEST else 0


def save(data: dict[str, Any], now: float | None = None) -> None:
    """Save the payload's window size for its session, if it has changed."""
    path, size = _file(data.get("session_id")), size_in(data)
    if path is None or not size or load(data["session_id"]) == size:
        return  # the status line runs after every reply: write only news
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")  # status lines run side by side
    tmp.write_text(str(size))
    tmp.replace(path)
    _prune(path.parent, time.time() if now is None else now)


def load(session_id: str) -> int:
    path = _file(session_id)
    if path is None:
        return 0
    try:
        size = int(path.read_text().strip())
    except (OSError, ValueError):
        return 0
    return size if SMALLEST <= size <= LARGEST else 0


def _prune(where: Path, now: float) -> None:
    """Remove files of sessions not heard from in a month: only ones named as ours."""
    for path in where.iterdir():
        if SESSION_ID.fullmatch(path.name):
            with contextlib.suppress(OSError):
                if now - path.stat().st_mtime > KEEP_SECONDS:
                    path.unlink()
