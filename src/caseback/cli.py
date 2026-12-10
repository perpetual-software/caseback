"""Command line entry point.

caseback [options]               the dashboard
caseback agents                  which agents caseback can read, and which it found
caseback <agent> <command> ...   a command an agent adapter provides
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import shutil
import sys
import time
from collections.abc import Sequence
from pathlib import Path

from caseback import __version__, events, restore
from caseback.agents import registry
from caseback.agents.base import Agent, AgentOptions
from caseback.agents.io import cache_path
from caseback.collect import gather
from caseback.export import snapshot_json
from caseback.model import Conversation, Session, Snapshot
from caseback.ui.text import Painter
from caseback.ui.view import Context, render

DESCRIPTION = (
    "A live terminal view of the coding-agent sessions running on this machine. With tmux,\n"
    "it's also where you work from: jump into a session, come back, and start new ones."
)
EPILOG = """\
other commands:
  caseback agents                 list installed agent adapters and their commands
  caseback wait [WORDS]           wait until a session needs you or finishes (--help)
  caseback <agent> <command>      run an adapter-specific command (see `caseback agents`)

keys:
  c / / / ?   toggle compact cards, filter sessions, or show all keys
  X           close the selected session (asks first)
  D           close idle sessions you've reviewed (asks first)
with tmux:
  Enter       jump into the selected session; it opens beside caseback
  Ctrl-\\      come back to caseback; press again to widen the list
  n / r       start a new session, or pick up a past conversation
  R           restart the selected session in its pane (asks first)
  u           reopen sessions ended by a machine or tmux restart

Started outside tmux while tmux is running, caseback opens in a tmux window of
its own (--here keeps it where it is). caseback reads the agents' local files and
never writes to them. It runs an agent's own command when you press n, r, R or u,
ends sessions when you confirm X, D or R, runs an agent's usage command
(agy usage) while it runs (--no-usage-commands stops it), and lists agy's models
(agy models) when you pick agy in n.
caseback itself sends nothing over the network.
"""


def _non_negative_int(value: str) -> int:
    try:
        n = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid int value: {value!r}") from exc
    if n < 0:
        raise argparse.ArgumentTypeError("must be 0 or greater")
    return n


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
        "--no-usage-commands",
        action="store_true",
        help="don't run agents' own usage-limit commands in the background",
    )
    ap.add_argument(
        "--desktop",
        action="store_true",
        help="include sessions run by desktop apps rather than terminals",
    )
    ap.add_argument(
        "--bell",
        action="store_true",
        help="ring when a session finishes, needs you, or an exhausted usage limit resets",
    )
    ap.add_argument(
        "--window",
        type=_non_negative_int,
        default=0,
        metavar="TOKENS",
        help="context window for the gauge (default: per session)",
    )
    out = ap.add_mutually_exclusive_group()
    out.add_argument("--once", action="store_true", help="print one snapshot and exit")
    out.add_argument("--json", action="store_true", help="print one snapshot as JSON and exit")
    out.add_argument(
        "--watch",
        action="store_true",
        help="print the sessions as JSON, then a JSON line for each change, until stopped",
    )
    ap.add_argument(
        "--demo",
        action="store_true",
        help="show made-up sessions instead of real ones (safe to screenshot)",
    )
    ap.add_argument(
        "--compact",
        action="store_true",
        help="start with compact 3-line cards so more sessions fit on screen",
    )
    ap.add_argument(
        "--no-animation",
        action="store_true",
        help="no spinners; redraw only for changes, keys, and once a minute",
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
        except Exception as exc:
            rows.append((spec.id, "?", f"failed to load: {exc}", spec.origin, "-"))
            continue
        name = agent.name
        try:
            found = "yes" if agent.available() else "no"
        except Exception as exc:
            found = f"unreadable: {exc}"
        try:
            commands = ", ".join(sorted(agent.commands())) or "-"
        except Exception:
            commands = "-"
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
    if argv[:1] == ["wait"]:
        return wait_command(argv[1:])
    if argv and argv[0] in registry.specs():
        return run_agent_command(argv[0], argv[1:])
    return dashboard(parse_args(argv), argv)


def _write_line(line: str) -> None:
    sys.stdout.write(line + "\n")
    sys.stdout.flush()


def wait_command(argv: Sequence[str]) -> int:
    """`caseback wait`: block until a session needs you, finishes, or the like."""
    ap = argparse.ArgumentParser(
        prog="caseback wait",
        description="Wait until a session needs you or finishes (by default), print it as "
        "a JSON line, and exit. Exits 124 if --timeout passes first.",
    )
    ap.add_argument("words", nargs="*", help="only sessions with all these words, as / filters")
    ap.add_argument(
        "--for",
        dest="until",
        choices=events.WAITS,
        default="attention",
        help="attention: needs you or finishes (default); needs-you and idle: already so "
        "counts; done and ended: only a change after caseback wait starts",
    )
    ap.add_argument("--timeout", type=float, metavar="SECONDS", help="give up after this long")
    ap.add_argument("-a", "--agent", action="append", metavar="ID", help="only this agent")
    ap.add_argument("-i", "--interval", type=float, default=2.0, metavar="SECONDS")
    ap.add_argument("--no-usage-commands", action="store_true", help=argparse.SUPPRESS)
    args = ap.parse_args(argv)
    args.demo = args.all = args.desktop = False
    agents, problems = watched_agents(args, str(Path.home()))
    deadline = None if args.timeout is None else time.time() + max(args.timeout, 0)
    try:
        found = events.wait(
            events.follow(
                lambda now: gather(agents, now, problems),
                max(args.interval, 0.5),
                deadline=deadline,
            ),
            until=args.until,
            query=" ".join(args.words),
            deadline=deadline,
        )
    except KeyboardInterrupt:
        return 130
    if found is None:
        return events.TIMED_OUT
    _write_line(json.dumps(found))
    return 0


def watched_agents(args: argparse.Namespace, home: str) -> tuple[list[Agent], dict[str, str]]:
    """The adapters to read, and any that couldn't be loaded."""
    if args.demo:
        from caseback.demo import demo_agents  # noqa: PLC0415  (only --demo needs it)

        return demo_agents(home=home, started=time.time()), {}
    options = AgentOptions(
        include_exited=args.all,
        include_desktop=args.desktop,
        usage_commands=not args.no_usage_commands,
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
    if args.watch:
        with contextlib.suppress(KeyboardInterrupt, BrokenPipeError):  # stopped, or reader gone
            events.watch(
                events.follow(load, max(args.interval, 0.5)),
                _write_line,
                gone=lambda: events.reader_gone(sys.stdout.fileno()),
            )
        return 0

    painter = make_painter(args.no_color)
    animate = not (args.no_animation or os.environ.get("REDUCED_MOTION"))
    if args.once:
        now = time.time()
        cols = shutil.get_terminal_size((120, 40)).columns
        ctx = Context(
            now=now,
            width=cols - 1,
            home=home,
            painter=painter,
            context_window=args.window,
            compact=args.compact,
            animate=animate,
        )
        print(render(load(now), ctx))
        return 0

    if not sys.stdout.isatty():
        print("caseback: the live view needs a terminal; try --once or --json", file=sys.stderr)
        return 2

    from caseback.launch import Launcher  # noqa: PLC0415
    from caseback.ui.live import LiveView  # noqa: PLC0415  (termios: POSIX only)
    from caseback.ui.tmux import Start, Tmux, move_into_tmux  # noqa: PLC0415

    extra_env = tuple(dict.fromkeys(var for agent in agents for var in agent.env))
    if not (args.demo or args.here) and "TMUX" not in os.environ:
        move_into_tmux(argv, extra_env=extra_env)  # returns only if there is no tmux to move into

    tmux = None if args.demo else Tmux.find()  # demo sessions' pids aren't theirs

    def move(start: Start) -> bool:
        return move_into_tmux(argv, beside=start, extra_env=extra_env)

    by_id = {agent.id: agent for agent in agents}

    def close(session: Session) -> str | None:
        agent = by_id.get(session.agent)
        if agent is None:
            return "its agent isn't loaded"
        try:
            return agent.close(session)
        except Exception as exc:  # a plugin's bug mustn't end the dashboard
            return f"its adapter failed: {exc}"

    def restart(session: Session) -> tuple[list[str], tuple[str, ...]] | str | None:
        """How to start `session` again, why it can't be, or None if its agent can't."""
        agent = by_id.get(session.agent)
        if agent is None:
            return None
        try:
            command = agent.restart_command(session)
            return (command, agent.env) if command else agent.restart_refused(session) or None
        except Exception:  # a plugin's bug mustn't end the dashboard
            return None

    def reopen(kept: restore.Kept) -> tuple[list[str], tuple[str, ...]] | None:
        """How to pick up a session a restart ended: its agent's resume command."""
        agent = by_id.get(kept.agent)
        if agent is None:
            return None
        conversation = Conversation(kept.agent, kept.session_id, kept.title, kept.cwd, 0.0)
        try:
            command = agent.resume_command(conversation)
        except Exception:  # a plugin's bug mustn't end the dashboard
            return None
        return (command, agent.env) if command else None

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
        compact=args.compact,
        animate=animate,
        close=None if args.demo else close,  # demo sessions' pids aren't theirs
        restart=None if args.demo else restart,
        marks=None if args.demo else cache_path("live", "done.json"),
        running=None if args.demo else cache_path("live", "running.json"),
        reopen=None if args.demo else reopen,
        only_agents=frozenset(by_id) if args.agent else None,
        git=not args.demo,
    ).run()
    return 0
