"""Command line entry point.

caseback [options]               the dashboard
caseback agents                  which agents caseback can read, and which it found
caseback <agent> <command> ...   a command an agent adapter provides
"""

from __future__ import annotations

import argparse
import os
import shutil
import sys
import time
from collections.abc import Sequence
from pathlib import Path

from caseback import __version__
from caseback.agents import registry
from caseback.agents.base import Agent, AgentOptions
from caseback.collect import gather
from caseback.export import snapshot_json
from caseback.model import Snapshot
from caseback.ui.text import Painter
from caseback.ui.view import Context, render

DESCRIPTION = (
    "A live terminal view of the coding-agent sessions running on this machine. With tmux,\n"
    "it's also where you work from: jump into a session, come back, and start new ones."
)
EPILOG = """\
other commands:
  caseback agents                 list the agents caseback can read, and which it found
  caseback claude statusline      Claude Code status-line command; also feeds plan
                                  usage limits to the dashboard (see the README)

keys, with tmux:
  Enter       jump into the selected session; it opens beside caseback
  Ctrl-\\      come back to caseback; press again to widen the list
  n / r       start a new session, or pick up a past conversation

Started outside tmux while tmux is running, caseback opens in a tmux window of
its own (--here keeps it where it is). caseback reads the agents' local files and
never writes to them. It runs an agent's own command when you press n or r, and
`agy usage` for Antigravity CLI's limits while agy runs (--no-agy-usage stops it).
caseback itself sends nothing over the network.
"""


def parse_args(argv: Sequence[str]) -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        prog="caseback",
        description=DESCRIPTION,
        epilog=EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument(
        "-a",
        "--agent",
        action="append",
        metavar="ID",
        help="watch only this agent; repeat for more (default: every agent found)",
    )
    ap.add_argument(
        "-i",
        "--interval",
        type=float,
        default=2.0,
        metavar="SECONDS",
        help="how often to re-read sessions (default: 2)",
    )
    ap.add_argument("--all", action="store_true", help="include sessions that have exited")
    ap.add_argument(
        "--no-agy-usage",
        action="store_true",
        help="don't run `agy usage` (every 5 minutes while agy runs) for its usage limits",
    )
    ap.add_argument(
        "--desktop",
        action="store_true",
        help="include sessions run by desktop apps, such as the Claude desktop app",
    )
    ap.add_argument(
        "--bell",
        action="store_true",
        help="ring the terminal bell when a session finishes or needs you",
    )
    ap.add_argument(
        "--window",
        type=int,
        default=0,
        metavar="TOKENS",
        help="context window for the gauge (default: per session)",
    )
    out = ap.add_mutually_exclusive_group()
    out.add_argument("--once", action="store_true", help="print one snapshot and exit")
    out.add_argument("--json", action="store_true", help="print one snapshot as JSON and exit")
    ap.add_argument(
        "--demo",
        action="store_true",
        help="show made-up sessions instead of real ones (safe to screenshot)",
    )
    ap.add_argument(
        "--here",
        action="store_true",
        help="stay in this terminal; otherwise, when tmux is running, caseback opens in a "
        "tmux window of its own, so a session can be put beside it",
    )
    ap.add_argument("--no-color", action="store_true", help="plain text, no colour")
    ap.add_argument("-V", "--version", action="version", version=f"caseback {__version__}")
    return ap.parse_args(argv)


def make_painter(no_color: bool) -> Painter:
    """Colour unless asked not to (flag or NO_COLOR) or writing to a pipe (unless FORCE_COLOR)."""
    if no_color or os.environ.get("NO_COLOR"):
        color = False
    else:
        color = bool(os.environ.get("FORCE_COLOR")) or sys.stdout.isatty()
    truecolor = os.environ.get("COLORTERM", "").lower() in ("truecolor", "24bit")
    return Painter(color=color, truecolor=truecolor)


# ── subcommands ─────────────────────────────────────────────────────────────
def list_agents() -> int:
    """`caseback agents`: every adapter, whether its agent is on this machine, its commands."""
    rows = [("ID", "AGENT", "ON THIS MACHINE", "FROM", "COMMANDS")]
    for spec in registry.specs().values():
        try:
            agent = spec.load()(AgentOptions())
            name, found = agent.name, "yes" if agent.available() else "no"
            commands = ", ".join(sorted(agent.commands())) or "-"
        except Exception as exc:
            name, found, commands = "?", f"failed to load: {exc}", "-"
        rows.append((spec.id, name, found, spec.origin, commands))
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    for r in rows:
        print("  ".join(cell.ljust(w) for cell, w in zip(r, widths, strict=True)).rstrip())
    return 0


def run_agent_command(agent_id: str, argv: Sequence[str]) -> int:
    """`caseback <agent> <command> [args]`."""
    try:
        commands = registry.specs()[agent_id].load()(AgentOptions()).commands()
    except Exception as exc:
        print(f"caseback {agent_id}: couldn't load the adapter: {exc}", file=sys.stderr)
        return 1
    if not argv or argv[0] not in commands:
        names = ", ".join(sorted(commands)) or "none"
        print(f"caseback {agent_id}: commands: {names}", file=sys.stderr)
        return 2
    return commands[argv[0]](argv[1:])


# ── dashboard ───────────────────────────────────────────────────────────────
def main(argv: Sequence[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else list(argv)
    if os.name == "nt":
        print(
            "caseback: Windows is not supported yet (it needs a POSIX terminal).", file=sys.stderr
        )
        return 2
    if argv[:1] == ["agents"]:
        return list_agents()
    if argv and argv[0] in registry.specs():
        return run_agent_command(argv[0], argv[1:])
    return dashboard(parse_args(argv), argv)


def watched_agents(args: argparse.Namespace, home: str) -> tuple[list[Agent], dict[str, str]]:
    """The adapters to read, and any that couldn't be loaded."""
    if args.demo:
        from caseback.demo import DemoAgent  # noqa: PLC0415  (only --demo needs it)

        return [DemoAgent(home=home, started=time.time())], {}
    options = AgentOptions(
        include_exited=args.all, include_desktop=args.desktop, usage_commands=not args.no_agy_usage
    )
    loaded = registry.load(args.agent, options)
    return loaded.agents, loaded.problems


def no_tmux_reason(demo: bool) -> str:
    """Why caseback can't jump into or start sessions, said after "jumping into a session"."""
    if demo:
        return "is off in --demo, whose sessions are made up"
    if sys.platform == "darwin":
        return "needs tmux (brew install tmux)"
    return "needs tmux (install it with your package manager)"


def dashboard(args: argparse.Namespace, argv: Sequence[str] = ()) -> int:
    home = str(Path.home())
    agents, problems = watched_agents(args, home)

    def load(now: float) -> Snapshot:
        return gather(agents, now, problems)

    if args.json:
        print(snapshot_json(load(time.time())))
        return 0

    painter = make_painter(args.no_color)
    if args.once:
        now = time.time()
        cols = shutil.get_terminal_size((120, 40)).columns
        ctx = Context(
            now=now, width=cols - 1, home=home, painter=painter, context_window=args.window
        )
        print(render(load(now), ctx))
        return 0

    if not sys.stdout.isatty():
        print("caseback: the live view needs a terminal; try --once or --json", file=sys.stderr)
        return 2

    from caseback.launch import Launcher  # noqa: PLC0415
    from caseback.ui.live import LiveView  # noqa: PLC0415  (termios: POSIX only)
    from caseback.ui.tmux import Start, Tmux, move_into_tmux  # noqa: PLC0415

    if not (args.demo or args.here) and "TMUX" not in os.environ:
        move_into_tmux(argv)  # returns only if there is no tmux to move into

    tmux = None if args.demo else Tmux.find()  # demo sessions' pids aren't theirs

    def move(start: Start) -> bool:
        return move_into_tmux(argv, beside=start)

    LiveView(
        load,
        painter,
        interval=max(args.interval, 0.5),
        bell=args.bell,
        context_window=args.window,
        tmux=tmux,
        launcher=Launcher(agents, home, str(Path.cwd())) if tmux else None,
        move=None if args.here else move,
        no_tmux=no_tmux_reason(args.demo),
    ).run()
    return 0
