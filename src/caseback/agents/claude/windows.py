"""Each Claude Code session's context window size, and where it compacts.

Claude Code's transcripts don't say how big the model's context window is (200k or
1M), but its status-line command is told: `context_window.context_window_size`.
`caseback claude statusline` saves it, one small file per session in
`~/.cache/caseback/claude/windows/`, and the adapter reads it from there. Without
the status line, the card guesses as before.

Claude Code compacts a conversation before the window is full: at 400k on a 1M model
unless you set it otherwise (`/autocompact`). It doesn't say where, but since 2.1.336
its `used_percentage` is of that point (before, of the whole window), so the point is
`total_input_tokens * 100 / used_percentage`. The percentage is whole, so the point is
worked out only once a session is `TRUSTED_PERCENT` full, rounded to `ROUND_TO`, and
the most exact one kept: from the fullest reading, unless the setting has changed.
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
TRUSTED_PERCENT = 20  # below this, a whole percentage puts the point too far out
ROUND_TO = 10_000
CHANGED = 0.1  # an estimate this far from the one kept: the setting changed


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


def _number(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return 0.0
    return float(value)


def compaction_in(data: dict[str, Any], size: int) -> tuple[int, float]:
    """Where the payload's session compacts, and the percentage that says so; (0, 0)
    if it can't be told closely enough. At the window itself: `size`."""
    context = data.get("context_window")
    if not isinstance(context, dict) or not size:
        return 0, 0.0
    used, percent = (
        _number(context.get("total_input_tokens")),
        _number(context.get("used_percentage")),
    )
    if used <= 0 or not TRUSTED_PERCENT <= percent <= 100:
        return 0, 0.0
    point = used * 100 / percent
    if point >= size * (1 - CHANGED / 2):
        return size, percent  # at the window: auto-compact is off, or an older Claude Code
    return min(round(point / ROUND_TO) * ROUND_TO, size), percent


def save(data: dict[str, Any], now: float | None = None) -> None:
    """Save the payload's window size, and where it compacts, for its session, if they
    have changed."""
    path, size = _file(data.get("session_id")), size_in(data)
    if path is None or not size:
        return
    kept_size, kept_point, kept_percent = _read(path)
    point, percent = compaction_in(data, size)
    if (
        kept_size == size
        and kept_point
        and (
            not point
            or (percent < kept_percent and abs(point - kept_point) <= CHANGED * kept_point)
        )
    ):
        point, percent = kept_point, kept_percent  # what's kept is as good or better
    if (size, point, percent) == (kept_size, kept_point, kept_percent):
        return  # the status line runs after every reply: write only news
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")  # status lines run side by side
    tmp.write_text(f"{size} {point} {percent:g}" if point else str(size))
    tmp.replace(path)
    _prune(path.parent, time.time() if now is None else now)


def _read(path: Path) -> tuple[int, int, float]:
    """(window size, compaction point, the percentage it came from); zeros if unknown."""
    try:
        parts = path.read_text().split()
        size = int(parts[0])
        point, percent = (int(parts[1]), float(parts[2])) if len(parts) >= 3 else (0, 0.0)
    except (OSError, ValueError, IndexError):
        return 0, 0, 0.0
    if not SMALLEST <= size <= LARGEST:
        return 0, 0, 0.0
    if not SMALLEST <= point <= size:
        point, percent = 0, 0.0
    return size, point, percent


def load(session_id: str) -> int:
    """The session's window size; 0 if not told."""
    path = _file(session_id)
    return 0 if path is None else _read(path)[0]


def compacts_at(session_id: str) -> int:
    """Where the session compacts, if known and short of its window; else 0."""
    path = _file(session_id)
    if path is None:
        return 0
    size, point, _ = _read(path)
    return point if point and point < size else 0


def _prune(where: Path, now: float) -> None:
    """Remove files of sessions not heard from in a month: only ones named as ours."""
    for path in where.iterdir():
        if SESSION_ID.fullmatch(path.name):
            with contextlib.suppress(OSError):
                if now - path.stat().st_mtime > KEEP_SECONDS:
                    path.unlink()
