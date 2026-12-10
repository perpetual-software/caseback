"""Antigravity CLI usage limits, from `agy usage --json`.

agy keeps no copy of its quota on disk: it asks Google's servers. So while an agy
session is running, caseback runs `agy usage --json` in the background at most
once every `REFRESH_SECONDS` (it takes a few seconds) and keeps the answer in
`~/.cache/caseback/antigravity/usage.json`, where `caseback --json` and a
restarted caseback find it. `--no-usage-commands` turns this off.

Models are grouped, and each group has a 5-hour and a weekly allowance. Groups
you haven't used are left out, unless none has been used.
"""

from __future__ import annotations

import json
import subprocess
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from caseback.agents.io import cache_path, parse_timestamp, read_json, write_json_atomic
from caseback.model import LimitWindow, UsageLimits

REFRESH_SECONDS = 300
TIMEOUT_SECONDS = 30
WINDOW_LABELS = {"5h": "5h", "weekly": "week"}
ORDER = list(WINDOW_LABELS.values())

Runner = Callable[[], str]


def cache_file() -> Path:
    return cache_path("antigravity", "usage.json")


def run_usage() -> str:
    """agy's own answer, as JSON text; "" if it couldn't be had."""
    try:
        return subprocess.run(
            ["agy", "usage", "--json"],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=TIMEOUT_SECONDS,
            stdin=subprocess.DEVNULL,
            check=False,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def parse(text: str, *, include_hidden: bool = False) -> list[dict[str, Any]]:
    """The windows in `agy usage --json`, as plain data: label, used percent, reset time."""
    try:
        groups = json.loads(text)["command"]["data"]["groups"]
    except (ValueError, KeyError, TypeError):
        return []
    found: list[tuple[str, list[dict[str, Any]]]] = []
    for group in groups if isinstance(groups, list) else []:
        if not isinstance(group, dict):
            continue
        windows = []
        for bucket in group.get("buckets") or []:
            if not isinstance(bucket, dict) or bucket.get("window") not in WINDOW_LABELS:
                continue
            try:
                used = (1 - float(bucket["remaining_fraction"])) * 100
            except (KeyError, TypeError, ValueError):
                continue
            windows.append({
                "label": WINDOW_LABELS[bucket["window"]],
                "used_percent": round(min(max(used, 0.0), 100.0), 1),
                "resets_at": parse_timestamp(bucket.get("reset_time") or ""),
            })  # fmt: skip
        if windows:
            windows.sort(key=lambda w: ORDER.index(str(w["label"])))  # 5h first, as Claude's
            found.append((_short(str(group.get("name") or "")), windows))
    touched = [(name, w) for name, w in found if any(x["used_percent"] > 0 for x in w)]
    shown = touched or found[:1]
    for name, windows in found:
        visible = (name, windows) in shown
        for w in windows:
            group_label = f"{name} {w['label']}"
            if include_hidden:
                w["alert_label"] = group_label
                w["visible"] = visible
            if visible and len(shown) > 1:
                w["label"] = group_label
    if include_hidden:
        return [w for _, windows in found for w in windows]
    return [w for _, windows in shown for w in windows]


def _short(group: str) -> str:
    """`Gemini Models` -> `gemini`; `Claude and GPT models` -> `claude/gpt`."""
    name = group.lower().removesuffix(" models").replace(" and ", "/")
    return name or "models"


class UsageReader:
    """The newest usage limits, refreshed in the background while agy runs."""

    def __init__(self, enabled: bool = True, run: Runner = run_usage) -> None:
        self.enabled = enabled
        self.run = run
        self._thread: threading.Thread | None = None
        self._failed_at = 0.0  # when `agy usage` last gave no answer

    def limits(self, agent: str, name: str, now: float, agy_running: bool) -> UsageLimits | None:
        saved = self._load()
        stale = saved is None or now - saved[0] >= REFRESH_SECONDS
        # one that failed (logged out, offline) isn't run again on every refresh
        due = abs(now - self._failed_at) >= REFRESH_SECONDS
        if self.enabled and agy_running and stale and due and not self.refreshing:
            self._thread = threading.Thread(target=self.refresh, daemon=True)
            self._thread.start()
        if saved is None:
            return None
        captured, windows, alerts = saved
        return UsageLimits(agent, name, captured, windows, alerts)

    @property
    def refreshing(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def wait(self) -> None:
        if self._thread is not None:
            self._thread.join()

    def refresh(self) -> None:
        windows = parse(self.run(), include_hidden=True)
        if not windows:
            self._failed_at = time.time()
            return  # keep the last good answer
        try:
            write_json_atomic(cache_file(), {"captured_at": time.time(), "windows": windows})
        except OSError:
            return

    def _load(self) -> tuple[float, tuple[LimitWindow, ...], tuple[LimitWindow, ...]] | None:
        data = read_json(cache_file())
        if not isinstance(data, dict):
            return None
        try:
            windows = tuple(
                LimitWindow(str(w["label"]), float(w["used_percent"]), float(w["resets_at"]))
                for w in data["windows"]
                if w.get("visible", True)
            )
            alerts = tuple(
                LimitWindow(str(w["alert_label"]), float(w["used_percent"]), float(w["resets_at"]))
                for w in data["windows"]
                if "alert_label" in w
            )
            return float(data["captured_at"]), windows, alerts
        except (ValueError, KeyError, TypeError):
            return None
