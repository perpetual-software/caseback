"""Colours and glyphs. Colours are SGR parameter strings for `Painter.paint`."""

from __future__ import annotations

from caseback.model import Status


def fg(n: int) -> str:
    return f"38;5;{n}"


def bold(sgr: str) -> str:
    return f"1;{sgr}" if sgr else "1"


BORDER = fg(240)
MUTED = fg(245)
TEXT = fg(252)
ACCENT = fg(105)  # Perpetual light indigo, #818CF8
AGENT = fg(183)  # agent name, shown when several agents are on screen; see agent_colour
ERROR = fg(203)
TOOL = fg(110)
FILE = fg(180)
TOKENS = fg(146)
RECAP = fg(151)
SELECTED = fg(231)
GAUGE_EMPTY = fg(237)
OK, WARN, BAD = fg(114), fg(214), fg(203)
ITALIC = "3"

STATUS_STYLE: dict[Status, tuple[str, str]] = {  # colour, glyph
    Status.WAITING: (fg(177), "◆"),
    Status.BUSY: (fg(214), "●"),
    Status.WATCHING: (fg(180), "◑"),
    Status.IDLE: (fg(114), "○"),
    Status.NEW: (fg(110), "◌"),
    Status.EXITED: (fg(203), "✕"),
    Status.OTHER: (fg(110), "?"),
}
# an idle session that finished while you were watching caseback and that you haven't looked at
DONE_STYLE = (fg(85), "✓")
SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
SPARK_GLYPHS = " ▁▂▃▄▅▆▇█"
SPARK_RAMP = (24, 30, 31, 37, 38, 44, 45, 51)  # one cyan ramp, dim to bright
EVENT_STYLE = {
    "tool": ("⚙", TOOL),
    "said": ("◇", MUTED),
    "prompt": ("❯", ACCENT),
    "error": ("✗", ERROR),
}

# The Perpetual signature gradient, pink to indigo; 256-colour terminals get plain indigo.
GRADIENT = ((255, 128, 181), (144, 137, 252))


# Each agent's name keeps one colour everywhere, so its sessions are easy to pick out.
# The name is always written too: colour only helps.
AGENT_COLOURS = {"claude": fg(216), "antigravity": fg(75)}
_SPARE_AGENT_COLOURS = (fg(183), fg(150), fg(217), fg(117), fg(223))


def agent_colour(agent: str) -> str:
    """The colour of an agent's name; agents caseback doesn't ship get a steady spare."""
    if agent in AGENT_COLOURS:
        return AGENT_COLOURS[agent]
    return _SPARE_AGENT_COLOURS[sum(agent.encode()) % len(_SPARE_AGENT_COLOURS)]


def level(fraction: float) -> str:
    """Green below half, amber below 80%, red above."""
    return OK if fraction < 0.5 else WARN if fraction < 0.8 else BAD
