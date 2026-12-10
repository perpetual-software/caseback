"""Colours and glyphs. Colours are SGR parameter strings for `Painter.paint`.

Primary text uses the terminal's default foreground (`""`) so cards stay
legible on both dark and light terminal themes.
"""

from __future__ import annotations

import zlib

from caseback.model import Status


def fg(n: int) -> str:
    return f"38;5;{n}"


def bold(sgr: str) -> str:
    return f"1;{sgr}" if sgr else "1"


BORDER = fg(242)
MUTED = fg(244)
TEXT = ""  # terminal default foreground: readable on both dark and light backgrounds
ACCENT = fg(105)  # Perpetual light indigo, #818CF8
AGENT = fg(141)  # fallback agent badge colour
ERROR = fg(203)
TOOL = fg(74)
FILE = fg(179)
TOKENS = fg(103)
RECAP = fg(71)
SELECTED = bold("")  # bold terminal foreground for the focused card border
GAUGE_EMPTY = fg(240)
OK, WARN, BAD = fg(71), fg(208), fg(203)
ITALIC = "3"

STATUS_STYLE: dict[Status, tuple[str, str]] = {  # colour, glyph
    Status.WAITING: (fg(170), "◆"),
    Status.BUSY: (fg(208), "●"),
    Status.WATCHING: (fg(179), "◑"),
    Status.IDLE: (fg(71), "○"),
    Status.NEW: (fg(74), "◌"),
    Status.EXITED: (fg(203), "✕"),
    Status.OTHER: (fg(74), "?"),
}
# an idle session that finished while you were watching caseback and that you haven't looked at
DONE_STYLE = (fg(42), "✓")
SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
SPARK_GLYPHS = " ▁▂▃▄▅▆▇█"
SPARK_RAMP = (24, 30, 31, 37, 38, 44, 45, 51)  # one cyan ramp, dim to bright
EVENT_STYLE = {
    "tool": ("⚙", TOOL),
    "said": ("◇", MUTED),
    "prompt": ("❯", ACCENT),
    "error": ("✗", ERROR),
    "compact": ("⇣", MUTED),
}

# The Perpetual signature gradient, pink to indigo; 256-colour terminals get plain indigo.
GRADIENT = ((255, 128, 181), (144, 137, 252))


# Deterministic per-agent palette (no vendor IDs hardcoded here).
# The agent's name is always written too: colour only helps.
_AGENT_PALETTE = (
    fg(209),  # warm coral
    fg(69),  # sky blue
    fg(141),  # lavender
    fg(75),  # azure
    fg(72),  # sage
    fg(176),  # orchid
    fg(216),  # peach
    fg(179),  # ochre
    fg(74),  # teal
    fg(114),  # leaf
    fg(211),  # rose
    fg(110),  # steel
)


def agent_colour(agent: str) -> str:
    """A steady colour for an agent id, derived deterministically without vendor special cases."""
    return _AGENT_PALETTE[zlib.crc32(agent.encode()) % len(_AGENT_PALETTE)]


def level(fraction: float) -> str:
    """Green below half, amber below 80%, red above."""
    return OK if fraction < 0.5 else WARN if fraction < 0.8 else BAD
