"""`caseback claude statusline`: a Claude Code status-line command that also feeds caseback.

Claude Code runs the status-line command after each reply with the session's
JSON on stdin. This one saves the plan limits for the dashboard and prints a
short line for Claude Code to show:

    Opus 5.5 · ctx 38% · 5h 12% ↻2h41m · week 30% ↻3d4h

It must be fast and must never fail: a non-zero exit blanks the status line.
"""

from __future__ import annotations

import contextlib
import json
import sys
import time
from collections.abc import Sequence
from typing import Any, TextIO

from caseback.agents.claude import limits
from caseback.ui.text import duration

GREEN, YELLOW, RED, DIM, RESET = "\033[32m", "\033[33m", "\033[31m", "\033[2m", "\033[0m"


def _level(percent: float) -> str:
    return GREEN if percent < 50 else YELLOW if percent < 80 else RED


def line(data: dict[str, Any], now: float) -> str:
    parts: list[str] = []
    model = data.get("model")
    if isinstance(model, dict) and model.get("display_name"):
        parts.append(str(model["display_name"]))
    context = data.get("context_window")
    if isinstance(context, dict) and isinstance(context.get("used_percentage"), int | float):
        parts.append(f"ctx {context['used_percentage']:.0f}%")
    for w in limits.windows(limits.raw_windows(data)):
        resets = f" {DIM}↻{duration(w.resets_at - now)}{RESET}" if w.resets_at > now else ""
        parts.append(f"{w.label} {_level(w.used_percent)}{w.used_percent:.0f}%{RESET}{resets}")
    return f" {DIM}·{RESET} ".join(parts) or "caseback"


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
    print(line(data, now), file=stdout)
    return 0
