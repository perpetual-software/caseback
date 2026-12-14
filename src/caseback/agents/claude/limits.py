"""Claude plan usage limits (the 5-hour and weekly windows).

Claude Code passes these to its status-line command on every refresh, and
nowhere else. `caseback claude statusline` saves the newest snapshot to a
cache file, and the adapter reads it from there.
"""

from __future__ import annotations

import json
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from caseback.agents.io import cache_path, read_json, write_json_atomic
from caseback.model import LimitWindow, UsageLimits

# Claude Code's names for the windows, in display order, with their labels.
WINDOW_LABELS = {"five_hour": "5h", "seven_day": "week"}


PLAN_REFRESH_SECONDS = 15 * 60
PLAN_LABELS = {
    "free": "Free",
    "pro": "Pro",
    "max": "Max",
    "team": "Team",
    "enterprise": "Enterprise",
}


def read_plan() -> str:
    """Keep only a known subscription name, never identity fields from auth status."""
    try:
        result = subprocess.run(
            ["claude", "auth", "status", "--json"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=3,
            check=True,
        )
        data = json.loads(result.stdout)
    except (OSError, subprocess.SubprocessError, ValueError, UnicodeError):
        return ""
    if not isinstance(data, dict) or data.get("loggedIn") is not True:
        return ""
    subscription = data.get("subscriptionType")
    return PLAN_LABELS.get(subscription.lower(), "") if isinstance(subscription, str) else ""


class PlanReader:
    """Keep only the label in memory. Back off on failed lookups too."""

    def __init__(self) -> None:
        self._label = ""
        self._next = 0.0
        self._thread: threading.Thread | None = None

    def get(self, *, background: bool) -> str:
        now = time.monotonic()
        if now >= self._next and not (self._thread and self._thread.is_alive()):
            self._next = now + PLAN_REFRESH_SECONDS
            if background:
                self._thread = threading.Thread(target=self._refresh, daemon=True)
                self._thread.start()
            else:
                self._refresh()
        return self._label

    def _refresh(self) -> None:
        self._label = read_plan()


def cache_file() -> Path:
    return cache_path("claude", "limits.json")


def _label(key: str) -> str:
    return WINDOW_LABELS.get(key, key.replace("_", " "))


def raw_windows(data: dict[str, Any]) -> dict[str, dict[str, float]]:
    """The usable limit windows in a status-line payload, keyed by Claude Code's names."""
    limits = data.get("rate_limits")
    if not isinstance(limits, dict):
        return {}
    out: dict[str, dict[str, float]] = {}
    for key, value in limits.items():
        if not isinstance(value, dict) or value.get("used_percentage") is None:
            continue
        try:
            out[str(key)] = {
                "used_percentage": float(value["used_percentage"]),
                "resets_at": float(value.get("resets_at") or 0),
            }
        except (TypeError, ValueError):
            continue
    return out


def windows(raw: dict[str, dict[str, float]]) -> tuple[LimitWindow, ...]:
    """Raw windows as `LimitWindow`s, known ones first."""
    order = list(WINDOW_LABELS)
    keys = sorted(raw, key=lambda k: order.index(k) if k in order else len(order))
    return tuple(
        LimitWindow(_label(k), raw[k]["used_percentage"], raw[k]["resets_at"]) for k in keys
    )


def save(
    raw: dict[str, dict[str, float]], path: Path | None = None, now: float | None = None
) -> None:
    """Write a snapshot atomically, so a reader never sees half a file."""
    if not raw:
        return  # API-key sessions have no plan limits: keep the last good snapshot
    path = path or cache_file()
    snapshot = {"captured_at": time.time() if now is None else now, "windows": raw}
    write_json_atomic(path, snapshot)


def load(agent: str, agent_name: str, path: Path | None = None) -> UsageLimits | None:
    data = read_json(path or cache_file())
    if not isinstance(data, dict):
        return None
    found = windows(raw_windows({"rate_limits": data.get("windows")}))
    if not found:
        return None
    try:
        captured = float(data.get("captured_at") or 0)
    except (TypeError, ValueError):
        captured = 0.0
    return UsageLimits(agent=agent, agent_name=agent_name, captured_at=captured, windows=found)
