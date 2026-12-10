"""`caseback claude statusline`: a Claude Code status-line command that also feeds caseback.

Claude Code runs the status-line command after each reply with the session's
JSON on stdin. This one saves the plan limits and the session's context window
size for the dashboard, and prints a
short line for Claude Code to show:

    Opus 5.5 · ctx 38% · 5h 12% ↻2h41m · week 30% ↻3d4h

It must be fast and must never fail: a non-zero exit blanks the status line.
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
import time
from collections.abc import Sequence
from typing import Any, TextIO

from caseback.agents.claude import limits, promptcache, windows
from caseback.ui.text import clean, duration

GREEN, YELLOW, RED, DIM, RESET = "\033[32m", "\033[33m", "\033[31m", "\033[2m", "\033[0m"


def _level(percent: float) -> str:
    return GREEN if percent < 50 else YELLOW if percent < 80 else RED


def line(data: dict[str, Any], now: float, *, color: bool | None = None) -> str:
    use_color = (not os.environ.get("NO_COLOR")) if color is None else color
    parts: list[str] = []
    model = data.get("model")
    if isinstance(model, dict) and model.get("display_name"):
        name = clean(model["display_name"])
        if name:
            parts.append(name)
    context = data.get("context_window")
    if isinstance(context, dict) and isinstance(context.get("used_percentage"), int | float):
        parts.append(f"ctx {context['used_percentage']:.0f}%")
    for w in limits.windows(limits.raw_windows(data)):
        pct = f"{w.used_percent:.0f}%"
        if use_color:
            resets = f" {DIM}↻{duration(w.resets_at - now)}{RESET}" if w.resets_at > now else ""
            parts.append(f"{w.label} {_level(w.used_percent)}{pct}{RESET}{resets}")
        else:
            resets = f" ↻{duration(w.resets_at - now)}" if w.resets_at > now else ""
            parts.append(f"{w.label} {pct}{resets}")
    sep = f" {DIM}·{RESET} " if use_color else " · "
    return sep.join(parts) or "caseback"


def main(
    argv: Sequence[str] = (), stdin: TextIO | None = None, stdout: TextIO | None = None
) -> int:
    """The `statusline` command. Takes no arguments; reads the payload from stdin."""
    stdin, stdout = stdin or sys.stdin, stdout or sys.stdout
    now = time.time()
    try:
        data = json.load(stdin)
    except ValueError:
        data = None
    if not isinstance(data, dict):
        print("caseback", file=stdout)
        return 0
    with contextlib.suppress(OSError):  # a read-only cache must not blank the status line
        limits.save(limits.raw_windows(data), now=now)
    with contextlib.suppress(OSError):
        windows.save(data, now=now)
    with contextlib.suppress(OSError):
        promptcache.save(data, now=now)
    print(line(data, now), file=stdout)
    return 0
