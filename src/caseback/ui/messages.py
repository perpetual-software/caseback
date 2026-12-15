"""Dashboard messaging. Keep tmux delivery and reply waits off the key loop."""

from __future__ import annotations

import queue
import threading
import time
from collections.abc import Callable
from pathlib import Path

from caseback import config, messaging, send
from caseback.agents.process import in_foreground
from caseback.model import Session, Snapshot
from caseback.ui import theme as t
from caseback.ui.text import Painter, char_width, clean, short_home
from caseback.ui.tmux import Tmux


def _wrap(text: str, cells: int) -> list[str]:
    lines = []
    line = ""
    used = 0
    for char in text:
        size = char_width(char)
        if line and used + size > cells:
            lines.append(line)
            line, used = "", 0
        line += char
        used += size
    return [*lines, line]


class Messages:
    def __init__(self) -> None:
        self.notices: queue.SimpleQueue[str] = queue.SimpleQueue()
        self.history: list[dict[str, str]] | None = None
        self.scroll = 0
        self._checked_at = -1.0
        self._problems: dict[str, str] = {}

    def readiness(self, snap: Snapshot, target: Session, tmux: Tmux) -> str:
        """Check each selected pane at most once per refresh. Delivery rechecks from scratch."""
        if snap.taken_at != self._checked_at:
            self._checked_at = snap.taken_at
            self._problems.clear()
        if target.key not in self._problems:
            live = [s for s in snap.sessions if s.key == target.key and s.alive]
            if len(live) != 1:
                self._problems[target.key] = (
                    "session closed" if not live else "session open in multiple processes"
                )
            else:
                _, issue = send.readiness(
                    live[0], tmux, several_lines=False, now=time.time(), in_fg=in_foreground
                )
                self._problems[target.key] = issue.reason if issue else ""
        return self._problems[target.key]

    def submit(self, target: Session, body: str, load: Callable[[float], Snapshot]) -> None:
        def worker() -> None:
            try:
                cfg = config.load_config()
                result = send.send(
                    target.key,
                    body,
                    expected=target,
                    load=load,
                    cfg=cfg,
                    terminal=True,
                    wait=cfg.send_history,
                    announce_wait=False,
                    timeout=send.DEFAULT_TIMEOUT,
                    on_status=self.notices.put,
                )
                if result.status == "done":
                    self.notices.put(f"Reply from {target.label} · M history")
                else:
                    self.notices.put(result.reason)
            except Exception as exc:
                self.notices.put(f"Delivery uncertain, check the session before retrying ({exc})")

        threading.Thread(target=worker, daemon=True).start()

    def open_history(self, *, reset_scroll: bool = True) -> None:
        self.history = messaging.history()
        if reset_scroll:
            self.scroll = 0

    def navigate(self, key: str, page: int) -> None:
        if key in ("M", "q", "Q", "\x1b", "\x03", "\r", "\n"):
            self.history = None
        elif key == "r":
            self.open_history()
        else:
            step = {"up": -1, "down": 1, "j": 1, "k": -1, "pgdn": page, "pgup": -page}
            self.scroll = max(0, self.scroll + step.get(key, 0))

    def history_lines(self, painter: Painter, cols: int, view: int) -> list[str]:
        cells = max(1, cols - 4)
        lines: list[tuple[str, str]] = []
        for row in self.history or []:
            for text, style in (
                (messaging.summary(row), t.ACCENT),
                ("› " + row["message"] if row["message"] else "", t.TEXT),
                ("↳ " + row["response"] if row["response"] else "", t.OK),
            ):
                if text:
                    lines.extend((part, style) for part in _wrap(text, cells))
            lines.append(("", ""))
        if not lines:
            empty = "No saved messages. Enable history = true under [send] to keep previews."
            lines.extend((part, t.MUTED) for part in _wrap(empty, cells))
        body_rows = max(0, view - 1)
        self.scroll = min(self.scroll, max(0, len(lines) - body_rows))
        page = [
            ("Message history · newest first", t.bold(t.TEXT)),
            *lines[self.scroll : self.scroll + body_rows],
        ]
        return [" " + painter.fit([item], cells) for item in page]

    @staticmethod
    def compose_lines(
        target: Session, body: str, problem: str, painter: Painter, *, cols: int, view: int
    ) -> list[str]:
        cells = max(1, cols - 3)
        header = [
            (f"Message → {clean(target.label)} · {clean(target.agent_name)}", t.bold(t.TEXT)),
            (f"{clean(target.key)}   {clean(short_home(target.cwd, str(Path.home())))}", t.MUTED),
            (problem or "Ready · Enter sends to this session", t.WARN if problem else t.OK),
        ][: max(1, view - 1)]
        prompt = _wrap("❯ " + body + "▏", cells)
        page = [*header, *((part, t.TEXT) for part in prompt[-max(1, view - len(header)) :])]
        return [" " + painter.fit([item], cells) for item in page]
