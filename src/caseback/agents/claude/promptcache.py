"""When each Claude Code session's prompt cache goes cold.

Claude Code caches the start of a conversation for 5 minutes or an hour after each
request, so the next prompt within that time costs far less. Its status-line command is
told when: `prompt_cache.expires_at` (epoch seconds; Claude Code 2.1.251 or later).
`caseback claude statusline` saves it, one small file per session in
`~/.cache/caseback/claude/prompt-cache/`, so a card can count down to it.
"""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any

from caseback.agents.claude import windows
from caseback.agents.io import cache_path

LONGEST = 2 * 3600  # an expiry further ahead than this isn't one


def folder() -> Path:
    return cache_path("claude", "prompt-cache")


def _file(session_id: object) -> Path | None:
    """The session's file; None for anything that isn't a session id (no paths)."""
    if isinstance(session_id, str) and windows.SESSION_ID.fullmatch(session_id):
        return folder() / session_id
    return None


def expires_in(data: dict[str, Any], now: float) -> float:
    """When the payload's session's cache goes cold; 0 if it isn't warm or doesn't say."""
    cache = data.get("prompt_cache")
    if not isinstance(cache, dict) or cache.get("warm") is not True:
        return 0.0
    at = cache.get("expires_at")
    if isinstance(at, bool) or not isinstance(at, int | float):
        return 0.0
    return float(at) if now < at <= now + LONGEST else 0.0


def save(data: dict[str, Any], now: float | None = None) -> None:
    """Save when the payload's session's cache goes cold, if that has changed."""
    path = _file(data.get("session_id"))
    if path is None or not isinstance(data.get("prompt_cache"), dict):
        return
    now = time.time() if now is None else now
    at = float(round(expires_in(data, now)))
    if at == load_from(path):
        return  # the status line runs after every reply: write only news
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")  # status lines run side by side
    tmp.write_text(f"{at:.0f}")
    tmp.replace(path)
    windows.prune(path.parent, time.time())  # files' times are the clock's


def load_from(path: Path) -> float:
    try:
        return float(path.read_text().strip() or 0)
    except (OSError, ValueError):
        return 0.0


def expires_at(session_id: str) -> float:
    """When the session's prompt cache goes cold, as last told; 0 if not told or cold."""
    path = _file(session_id)
    return 0.0 if path is None else load_from(path)
