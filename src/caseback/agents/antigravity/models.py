"""The models agy can start a session on, from `agy models`.

agy asks Google's servers, which takes a few seconds, so the list is fetched in the
background the first time it's wanted (when you pick agy in `n`), and kept a while.
"""

from __future__ import annotations

import subprocess
import threading
import time
from collections.abc import Callable

from caseback.model import ModelOption

TIMEOUT_SECONDS = 20
KEEP_SECONDS = 15 * 60  # how long a fetched list is used before asking again

Runner = Callable[[], str]


def run_models() -> str:
    """`agy models` as printed: a line per model, its id and name split by a tab."""
    try:
        return subprocess.run(
            ["agy", "models"],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=TIMEOUT_SECONDS,
            stdin=subprocess.DEVNULL,
            check=False,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def parse(text: str) -> list[ModelOption]:
    out = []
    for line in text.splitlines():
        model, tab, label = line.strip().partition("\t")
        if tab and model and " " not in model:  # not "Fetching available models..."
            out.append(ModelOption(model, label.strip()))
    return out


class ModelList:
    def __init__(self, run: Runner = run_models) -> None:
        self.run = run
        self._found: list[ModelOption] = []
        self._at = 0.0
        self._thread: threading.Thread | None = None

    def get(self) -> list[ModelOption]:
        """What's been found; starts finding them if not yet, or not lately."""
        stale = not self._found or time.monotonic() - self._at >= KEEP_SECONDS
        if stale and not self.fetching:
            self._thread = threading.Thread(target=self._fetch, daemon=True)
            self._thread.start()
        return list(self._found)

    @property
    def fetching(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def wait(self) -> None:
        if self._thread is not None:
            self._thread.join()

    def _fetch(self) -> None:
        found = parse(self.run())
        if found:  # keep the last good list
            self._found, self._at = found, time.monotonic()
