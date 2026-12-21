"""Command line entry point.

caseback [options]               the dashboard
caseback agents                  which agents caseback can read, and which it found
caseback <agent> <command> ...   a command an agent adapter provides
"""

from __future__ import annotations

import argparse
import contextlib
import math
import os
import re
import shlex
import shutil
import sqlite3
import sys
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from caseback import (
    __version__,
    ask,
    config,
    events,
    learning,
    messaging,
    restore,
    route,
    send,
    tasks,
    teams,
    usage,
)
from caseback.agents import registry
from caseback.agents.base import Agent, AgentOptions, clean_prompt, plain_model_id
from caseback.agents.io import cache_path
from caseback.agents.process import ancestors
from caseback.collect import gather
from caseback.export import dumps, snapshot_json
from caseback.model import Conversation, Session, Snapshot, Status
from caseback.ui.text import Painter
from caseback.ui.tmux import SESSION_KEY, Tmux
from caseback.ui.view import Context, render

DESCRIPTION = (
    "Run your coding agents from one terminal. With tmux, jump into a live session\n"
    "or start a new one. Route tasks by plan usage, project and model preferences\n"
    "with caseback ask, or a and H in the live view."
)
EPILOG = """\
other commands:
  caseback usage                  show local usage statistics (--help)
  caseback doctor                 check configuration, tools and local session readers
  caseback remote                 start a read-only browser dashboard on this computer
  caseback remote --phone         show a QR code for your existing tunnel (--help)
  caseback remote --pair          pair an installed phone/browser app (devices, revoke)
  caseback remote --control       opt-in interactive mode for paired devices (replies + send)
  caseback agents                 list installed agent adapters and their commands
  caseback route [PROMPT]         recommend the best provider and model right now (--help)
  caseback ask [PROMPT]           route a task, start a session in tmux, optionally wait (--help)
  caseback team <action>          coordinate a Caseback team from its Lead (--help)
  caseback wait [WORDS]           wait until a session needs you or finishes (--help)
  caseback send SESSION MESSAGE   type a message into a running session (off until you turn
                                  it on; --help)
  caseback <agent> <command>      run an adapter-specific command (see `caseback agents`)

keys:
  c / / / ?   toggle compact cards, filter sessions, or show all keys
  U           usage trends and Auto choices
  X           close the selected session (asks first)
  D           close idle sessions you've seen (asks first)
with tmux:
  Enter       jump into the selected session; it opens beside caseback
  Ctrl-\\      come back to caseback; press again to widen the list
  n / r       start a new session, or pick up a past conversation
  a / H       ask with the best provider, or hand off for a second opinion
  m / M       message the selected session or view local message history
  R           restart the selected session in its pane (asks first)
  u           reopen sessions ended by a machine or tmux restart

Started outside tmux while tmux is running, caseback opens in a tmux window of
its own (--here keeps it where it is). caseback reads the agents' local files and
never writes to them. It runs an agent's own command when you press n, r, R, u, a
or H, or run caseback ask; ends sessions when you confirm X, D or R, and the one
caseback ask --wait started once it has replied (not with --keep); runs an agent's
usage or plan command (agy usage, claude auth status) unless --no-usage-commands is
set; lists agy's models (agy models) when you pick agy in n or give route or ask a
--model; and types into a session only for caseback send or m, which are off until
you turn sending on in config.toml. Only caseback remote listens on loopback.
caseback makes no outbound network requests.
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
        help="skip usage and plan commands (agy usage, claude auth status)",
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
def list_agents(argv: Sequence[str] = ()) -> int:
    """`caseback agents`: every adapter, whether its agent is on this machine, its commands."""
    if list(argv) in (["-h"], ["--help"]):
        print("usage: caseback agents\n")
        print("List installed agent adapters, whether each agent is on this machine, and")
        print("their commands.")
        return 0
    if argv:
        print(f"caseback agents: takes no arguments: {' '.join(argv)}", file=sys.stderr)
        return 2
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


def doctor_command(argv: Sequence[str]) -> int:
    ap = argparse.ArgumentParser(
        prog="caseback doctor",
        description="Check local session readers, configuration and optional tools without "
        "running usage commands. Exit 1 for configuration or adapter errors.",
    )
    ap.parse_args(argv)
    print(f"caseback {__version__}  Python {sys.version.split()[0]}")
    cfg = config.load_config()
    print(
        f"config  {_safe(str(config.config_path()))}  (send {'on' if cfg.send_enabled else 'off'})"
    )
    for warning in cfg.warnings:
        print(f"  warning  {_safe(warning)}")
    for tool, feature in (("tmux", "jumping and launching"), ("git", "change summaries")):
        state = "available" if shutil.which(tool) else f"missing, {feature} unavailable"
        print(f"{tool}  {state}")

    loaded = registry.load(options=AgentOptions(usage_commands=False))
    snap = gather(loaded.agents, time.time(), loaded.problems)
    for agent in loaded.agents:
        sessions = [s for s in snap.sessions if s.agent == agent.id]
        count = "1 session" if len(sessions) == 1 else f"{len(sessions)} sessions"
        unknown = sum(s.status is Status.OTHER for s in sessions)
        limits = "found" if any(limit.agent == agent.id for limit in snap.limits) else "unavailable"
        print(f"{_safe(agent.name)}  {count} ({unknown} unknown state), limits {limits}")
    if not loaded.agents:
        print("No agents detected. Run caseback agents to see installed adapters.")
    for name, problem in snap.problems.items():
        print(f"  error  {_safe(name)}  {_safe(problem)}")
    return int(bool(cfg.warnings or snap.problems))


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
        return list_agents(argv[1:])
    if argv[:1] == ["remote"]:
        from caseback.remote.server import command  # noqa: PLC0415

        return command(argv[1:])
    subcommands = {
        "doctor": doctor_command,
        "usage": usage_command,
        "route": route_command,
        "ask": ask_command,
        "team": team_command,
        "wait": wait_command,
        "send": send_command,
    }
    if argv and argv[0] in subcommands:
        return subcommands[argv[0]](argv[1:])
    if argv and argv[0] in registry.specs():
        return run_agent_command(argv[0], argv[1:])
    return dashboard(parse_args(argv), argv)


def usage_command(argv: Sequence[str]) -> int:
    ap = argparse.ArgumentParser(
        prog="caseback usage", description="Local usage while the dashboard was running"
    )
    group = ap.add_mutually_exclusive_group()
    group.add_argument("--days", type=int, choices=(7, 30), default=30)
    group.add_argument("--clear", action="store_true", help="delete local usage and choice history")
    args = ap.parse_args(argv)
    cfg = config.load_config()
    for warning in cfg.warnings:
        print(f"{ap.prog}: {config.config_path()}: {warning}", file=sys.stderr)
    if args.clear:
        try:
            learning.clear()
        except learning.ERRORS:
            print("Cannot clear usage history", file=sys.stderr)
            return 1
        print("Cleared usage history")
        return 0
    if not cfg.learn:
        print(usage.DISABLED)
        return 0
    report = usage.report(time.time(), args.days)
    print("\n".join(report.lines()))
    return int(bool(report.error))


def _write_line(line: str) -> None:
    sys.stdout.write(line + "\n")
    sys.stdout.flush()


ROLE_HELP = (
    "what the task is: default, code, review, explore, plan, or a role of your own from "
    "config.toml (review, explore and plan start read-only)"
)
EXIT_CODES = "Exits 0 on success, 1 when no provider can take it, 2 on bad input"
SHOWN_ARG_CHARS = 200  # longer arguments (a prompt) are summarised when a command is shown
_UNSAFE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")  # control characters but \t, \n


def _safe(text: str) -> str:
    """Agent-written text, made safe to print: no escape sequence reaches the terminal."""
    return _UNSAFE.sub("", text)


def _shown(command: Sequence[str]) -> str:
    """`command` as a shell line, with a long prompt summarised rather than dumped."""
    return _safe(
        shlex.join(a if len(a) <= SHOWN_ARG_CHARS else f"<{len(a):,} characters>" for a in command)
    )


def _routing_options(ap: argparse.ArgumentParser, *, agent_help: str) -> None:
    ap.add_argument("--role", default="default", help=ROLE_HELP)
    ap.add_argument(
        "--strategy", choices=config.STRATEGIES, default="", help="how to rank providers"
    )
    ap.add_argument("--cwd", default="", help="the folder to work in (default: this one)")
    ap.add_argument("-a", "--agent", action="append", default=[], metavar="ID", help=agent_help)
    ap.add_argument("--model", default="", metavar="ID", help="use this model (and so its agent)")
    ap.add_argument(
        "--other-than", action="append", default=[], metavar="ID",
        help="never this agent (repeat, or separate with commas)",
    )  # fmt: skip
    ap.add_argument(
        "--read-only",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="start it read-only (plan mode), or not; by default, as its role says",
    )
    ap.add_argument("--json", action="store_true", help="print the result as JSON")
    ap.add_argument(
        "--no-usage-commands", action="store_true",
        help="skip usage and plan commands (agy usage, claude auth status)",
    )  # fmt: skip


@dataclass
class _Routing:
    cfg: config.RoutingConfig
    cwd: str
    agent: str
    others: list[str]
    agents: list[Agent]
    problems: dict[str, str]


def _bad_request(args: argparse.Namespace, cfg: config.RoutingConfig) -> str:
    """What's wrong with what `route` or `ask` was asked, or ""."""
    known = registry.specs()
    unknown = next((a for a in [*args.agent, *args.other_than] if a not in known), "")
    checks = [
        (len(args.agent) > 1, "give -a/--agent once"),
        (bool(unknown), f"unknown agent {unknown!r} (known: {', '.join(sorted(known))})"),
        (
            args.role not in cfg.roles,
            f"unknown role {args.role!r} (roles: {', '.join(cfg.role_names())})",
        ),
        (bool(args.model) and not plain_model_id(args.model), f"invalid model id: {args.model!r}"),
        (not Path(args.cwd).is_dir(), f"folder doesn't exist: {args.cwd}"),
    ]
    problem = next((message for bad, message in checks if bad), "")
    return problem or route.model_conflict(args.model, "".join(args.agent), args.other_than)


def _routing_setup(prog: str, args: argparse.Namespace) -> _Routing | int:
    """Check what `route` and `ask` were asked, and load what they need; an exit code if
    the request can't be right. A typo never quietly becomes some other request."""
    cfg = config.load_config()
    for warning in cfg.warnings:
        print(f"{prog}: {config.config_path()}: {warning}", file=sys.stderr)
    args.other_than = [o for given in args.other_than for o in given.split(",") if o]
    try:
        args.cwd = str(Path(args.cwd or ".").expanduser().resolve())
    except (OSError, RuntimeError) as exc:
        args.cwd = f"{args.cwd} ({exc})"
    problem = _bad_request(args, cfg)
    if problem:
        print(f"{prog}: {problem}", file=sys.stderr)
        return 2
    agent = args.agent[0] if args.agent else ""
    load_args = argparse.Namespace(
        demo=False,
        all=False,
        desktop=False,
        agent=[agent] if agent else None,
        no_usage_commands=args.no_usage_commands,
    )
    agents, problems = watched_agents(load_args, str(Path.home()))
    if agent in problems:
        print(f"{prog}: {agent}: {problems[agent]}", file=sys.stderr)
        return 1
    return _Routing(cfg, args.cwd, agent, args.other_than, agents, problems)


def _read_prompt(words: list[str]) -> str:
    """The prompt from the command line, or from stdin for `-` (undecodable bytes become �)."""
    if words == ["-"]:
        return sys.stdin.buffer.read().decode("utf-8", errors="replace")
    return " ".join(words)


def route_command(argv: Sequence[str]) -> int:
    """`caseback route`: recommend the best provider and model right now, without launching."""
    ap = argparse.ArgumentParser(
        prog="caseback route",
        description="Recommend the best provider and model for a task from live usage, pace, "
        f"and role preferences, without starting anything. {EXIT_CODES}.",
    )
    ap.add_argument(
        "prompt", nargs="*",
        help="the task, or - to read it from stdin: then only agents that can take a prompt "
        "are considered, and the command shown carries it",
    )  # fmt: skip
    _routing_options(ap, agent_help="consider only this agent")
    args = ap.parse_args(argv)
    setup = _routing_setup(ap.prog, args)
    if isinstance(setup, int):
        return setup
    now = time.time()
    decision = route.route(
        setup.agents,
        gather(setup.agents, now, setup.problems, routing=setup.cfg),
        cwd=setup.cwd,
        role=args.role,
        config=setup.cfg,
        strategy=args.strategy,
        history=learning.history(setup.cfg.learn, now),
        exclude_agents=setup.others,
        prefer_agent=setup.agent,
        prefer_model=args.model,
        read_only=args.read_only,
        prompt=clean_prompt(_read_prompt(args.prompt)),
        now=now,
    )
    if args.json:
        print(dumps(decision.to_dict(), indent=2))
    elif decision.selected is None:
        print(f"{ap.prog}: {_safe(decision.reason)}", file=sys.stderr)
    else:
        print(_safe(decision.reason))
        mode = " (read-only)" if decision.selected.read_only else ""
        print(f"command{mode}: {_shown(decision.selected.command)}")
        if decision.warm_session is not None:
            warm = decision.warm_session
            print(f"warm session here: {_safe(warm.label)} ({warm.key})")
    return 0 if decision.selected is not None else 1


def ask_command(argv: Sequence[str]) -> int:
    """`caseback ask`: route a prompt, start the chosen session in tmux, optionally wait."""
    ap = argparse.ArgumentParser(
        prog="caseback ask",
        description="Route a prompt to the best provider and model and start it in a tmux "
        "window. With --wait, act as a cross-provider sub-agent: print its reply, then close "
        f"the session it started (--keep leaves it open). {EXIT_CODES}, 124 if --timeout "
        "passes first, 130 if interrupted.",
    )
    ap.add_argument("prompt", nargs="*", help="the task, or - to read it from stdin")
    ap.add_argument(
        "--worktree",
        action="store_true",
        help="start on a new Git branch in a sibling worktree from HEAD, excluding "
        "uncommitted changes. Keep the worktree after the session ends",
    )
    _routing_options(ap, agent_help="use this agent")
    ap.add_argument(
        "--from", dest="parent", default="", metavar="KEY",
        help="the session this is for (agent:id, as in --json), shown as its parent",
    )  # fmt: skip
    ap.add_argument(
        "--dry-run", action="store_true", help="show the pick and its command; start nothing"
    )
    ap.add_argument(
        "--wait",
        action="store_true",
        help="wait for the reply, then close the session unless --keep is given",
    )
    ap.add_argument("--keep", action="store_true", help="with --wait, leave the session open after")
    ap.add_argument(
        "--timeout",
        type=float,
        metavar="SECONDS",
        help=f"with --wait, give up after this long, leaving the session running "
        f"(default: {int(ask.DEFAULT_WAIT_TIMEOUT)})",
    )
    ap.add_argument(
        "-i", "--interval", type=float, default=1.0, metavar="SECONDS",
        help="with --wait, how often to look (default: 1)",
    )  # fmt: skip
    args = ap.parse_args(argv)
    if (args.keep or args.timeout is not None) and not args.wait:
        ap.error("--keep and --timeout only apply with --wait")
    if args.parent and not SESSION_KEY.fullmatch(args.parent):
        ap.error(f"--from takes a session key, such as claude:<session id>: {args.parent!r}")
    setup = _routing_setup(ap.prog, args)
    if isinstance(setup, int):
        return setup
    agents, problems = setup.agents, setup.problems
    caller_agents: Sequence[Agent] | None = None
    caller_load: ask.LoadSnapshot | None = None
    env_agents: Sequence[Agent] = agents
    if setup.agent:
        # Caller identification must inspect every installed provider, even with -a/--agent.
        all_ns = argparse.Namespace(
            demo=False,
            all=False,
            desktop=False,
            agent=None,
            no_usage_commands=True,
        )
        all_agents, all_problems = watched_agents(all_ns, str(Path.home()))
        caller_agents = all_agents
        caller_load = lambda at: gather(all_agents, at, all_problems, routing=setup.cfg)  # noqa: E731
        env_agents = all_agents
    try:
        result = ask.ask(
            agents,
            _read_prompt(args.prompt),
            cwd=setup.cwd,
            role=args.role,
            cfg=setup.cfg,
            strategy=args.strategy,
            exclude_agents=setup.others,
            prefer_agent=setup.agent,
            prefer_model=args.model,
            read_only=args.read_only,
            parent=args.parent,
            worktree=args.worktree,
            dry_run=args.dry_run,
            wait=args.wait,
            keep=args.keep,
            timeout=args.timeout,
            interval=args.interval,
            load=lambda now: gather(agents, now, problems, routing=setup.cfg),
            on_status=lambda msg: print(f"{ap.prog}: {_safe(msg)}", file=sys.stderr),
            my_pid=os.getpid(),
            env_keys=_sender_env_keys(env_agents),
            caller_cwd=str(Path.cwd()),
            caller_agents=caller_agents,
            caller_load=caller_load,
        )
    except KeyboardInterrupt:
        if args.worktree:
            print(
                f"\n{ap.prog}: interrupted. Check git worktree list and tmux before retrying",
                file=sys.stderr,
            )
        else:
            print(f"\n{ap.prog}: stopped waiting; the session goes on in tmux", file=sys.stderr)
        return 130
    if args.json:
        print(dumps(result.to_dict(), indent=2))
    elif result.exit_code != 0:
        print(f"{ap.prog}: {_safe(result.reason)}", file=sys.stderr)
    elif result.status == "dry_run":
        print(_safe(result.reason))
        if result.worktree:
            print(f"would create worktree {_safe(result.worktree.description)}")
        mode = " (read-only)" if result.read_only else ""
        print(f"command{mode}: {_shown(result.command)}")
    elif result.status == "launched":
        print(_safe(result.reason))
        print(f"started in tmux pane {result.pane_id}: Enter on it in caseback jumps in")
    else:
        print(_safe(result.response))
    return result.exit_code


def _team_error(prog: str, code: str, reason: str, *, as_json: bool) -> int:
    if as_json:
        print(
            dumps(
                {
                    "schema_version": teams.SCHEMA_VERSION,
                    "ok": False,
                    "error": code,
                    "reason": reason,
                },
                indent=2,
            )
        )
    else:
        print(f"{prog}: {_safe(reason)}", file=sys.stderr)
    return 1


def _task_parser(ap: argparse.ArgumentParser) -> None:
    sub = ap.add_subparsers(dest="operation", required=True)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", help="print versioned JSON")
    common.add_argument("--no-usage-commands", action="store_true", help="skip plan commands")
    for op, desc in (("list", "resume the project board"), ("show", "show prompt and attempts")):
        view = sub.add_parser(op, parents=[common], help=desc)
        view.add_argument("--folder", help="read the saved board offline for this project folder")
        if op == "show":
            view.add_argument("id", type=int)
    add = sub.add_parser("add", parents=[common], help="save a task without launching it")
    add.add_argument("--role", default="code", help=ROLE_HELP)
    add.add_argument("--read-only", action="store_true", help="always require read-only mode")
    add.add_argument("--worktree", action="store_true", help="isolate writes in a worktree")
    add.add_argument(
        "--after",
        type=int,
        action="append",
        default=[],
        metavar="ID",
        help="require this task to finish first (repeat for multiple tasks)",
    )
    add.add_argument("prompt", nargs="+", help="task prompt, or - for stdin")
    cancel = sub.add_parser("cancel", parents=[common], help="retire an unstarted or failed task")
    cancel.add_argument("id", type=int)
    for op, desc in (("run", "launch a ready task"), ("retry", "relaunch a failed task")):
        launch = sub.add_parser(op, parents=[common], help=desc)
        launch.add_argument("id", type=int)
        launch.add_argument("--dry-run", action="store_true", help="preview without claiming")
        launch.add_argument("--wait", action="store_true", help="wait for a verified reply")
        launch.add_argument(
            "--timeout", type=float, help="seconds to wait per attempt (default 600)"
        )
        launch.add_argument(
            "--retries",
            type=int,
            choices=range(4),
            default=0,
            help="extra attempts on a provider error with --wait (default 0)",
        )


def _print_tasks(args: argparse.Namespace, folder: str, rows: list[tasks.Task]) -> int:
    result = tasks.handback(tasks.board_path(folder), rows[0]) if args.operation == "show" else None
    if args.json:
        print(
            dumps(
                {
                    "schema_version": teams.SCHEMA_VERSION,
                    "ok": True,
                    "project_cwd": folder,
                    "tasks": [t.to_dict() for t in rows],
                    **({"handback": result} if args.operation == "show" else {}),
                },
                indent=2,
            )
        )
        return 0
    if not rows:
        print("No saved tasks. Use caseback team task add to create one.")
    for task in rows:
        blocked = f" waiting for {task.blocked_by}" if task.blocked_by else ""
        prompt = " ".join(task.prompt.split())
        if len(prompt) > 92:
            prompt = prompt[:91] + "…"
        last = f" · {task.attempts[-1].member_id}" if task.attempts else ""
        if args.operation == "show":
            prompt = ""
        print(_safe(f"#{task.id}  {task.state:<9} {task.role}{blocked}{last}  {prompt}".rstrip()))
        if args.operation == "show":
            mode = "read-only" if task.read_only else ("worktree" if task.worktree else "default")
            print(f"Mode {mode} · prerequisites {task.after or 'none'}")
            print(_safe(task.prompt))
            for a in task.attempts:
                print(_safe(f"  {a.state} · {a.team_id} · {a.member_id}  {a.reason}"))
            if result and result["worktree_path"]:
                print(_safe(f"{result['worktree_path']} · {result['branch']}"))
            if result and result["response"]:
                print(_safe(result["response"]))
    return 0


def _run_task(
    args: argparse.Namespace,
    *,
    team: teams.TeamRecord,
    caller: teams.CallerIdentity,
    agents: Sequence[Agent],
    snap: Snapshot,
    tmux: Tmux,
    cfg: config.RoutingConfig,
    load: ask.LoadSnapshot,
) -> int:
    folder = team.project_cwd
    path = tasks.board_path(folder)
    board = tasks.refresh(path, snap, tmux)
    op = args.operation
    if op == "add":
        role = cfg.roles.get(args.role)
        if not role:
            raise tasks.BoardError("unknown_role", f"unknown role {args.role!r}")
        task = tasks.add(
            path,
            _read_prompt(args.prompt),
            role=args.role,
            read_only=team.read_only or role.read_only or args.read_only,
            worktree=args.worktree or cfg.teams.require_worktrees,
            after=args.after,
        )
        return _print_tasks(args, folder, [task])
    if op == "list":
        return _print_tasks(args, folder, list(board.values()))
    task = tasks.get(board, args.id)
    if op == "show":
        return _print_tasks(args, folder, [task])
    if op == "cancel":
        return _print_tasks(args, folder, [tasks.cancel(path, task.id)])

    def notice(message: str) -> None:
        print(f"caseback team task: {_safe(message)}", file=sys.stderr)

    def reserve(member: str) -> None:
        tasks.claim(path, task, team.team_id, member)

    outcome: teams.DelegateResult | teams.MemberResult
    for n in range(args.retries + 1):
        if n:
            cfg = config.load_config()
            snap = load(time.time())
            tmux.refresh(snap.sessions)
            check = teams.verify_lead(caller, snap, tmux, cfg)
            if not check.ok or not check.team or check.team.team_id != team.team_id:
                raise tasks.BoardError("lead_changed", "Lead changed before retry")
            team = check.team
            notice(f"retrying task {task.id} ({n}/{args.retries})")
        task.check_launch(retry=op == "retry" or n > 0)
        launch = teams.delegate(
            team,
            agents,
            snap,
            task.prompt,
            role=task.role,
            cfg=cfg,
            tmux=tmux,
            worktree=task.worktree,
            read_only=task.read_only,
            dry_run=args.dry_run,
            approval_ui_ready=True,
            on_status=notice,
            load_snap=load,
            load_cfg=config.load_config,
            on_reserved=reserve,
        )
        outcome = launch
        if not launch.ok:
            if launch.member_id:
                tasks.finish(path, team.team_id, launch.member_id, done=False, reason=launch.reason)
            break
        if args.dry_run or not args.wait:
            break
        outcome = teams.member_result(
            team.team_id,
            launch.member_id,
            load=load,
            tmux=tmux,
            wait=True,
            timeout=args.timeout,
            on_status=notice,
        )
        if outcome.status not in ("done", "failed", "cancelled"):
            break
        tasks.finish(
            path,
            team.team_id,
            launch.member_id,
            done=outcome.status == "done",
            reason=outcome.reason,
        )
        if outcome.status != "failed" or n == args.retries:
            break
        recorded = teams.load_team(team.team_id)
        member = recorded.member(launch.member_id) if recorded else None
        if not member or not member.provider_error:
            break
        task = tasks.get(tasks.read(path), task.id)
        if (
            task.attempts[-1].team_id != team.team_id
            or task.attempts[-1].member_id != launch.member_id
        ):
            break
    if args.json:
        data = outcome.to_dict()
        data["task"] = tasks.get(tasks.read(path), task.id).to_dict()
        print(dumps(data, indent=2))
    elif isinstance(outcome, teams.MemberResult):
        return _print_member_result("caseback team task", outcome, as_json=False)
    elif not outcome.ok:
        notice(outcome.reason)
    elif args.dry_run:
        print(_safe(f"{outcome.agent_name} — {outcome.reason}"))
    else:
        print(_safe(f"task {task.id} launched as {outcome.member_id} ({outcome.agent_name})"))
    return outcome.exit_code


def _team_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="caseback team",
        description="Coordinate a Caseback team from its Lead session. Off until config.toml has "
        "[teams] enabled = true.",
    )
    sub = ap.add_subparsers(dest="action", required=True)

    _task_parser(sub.add_parser("task", help="manage persistent tasks for this project"))
    dp = sub.add_parser("delegate", help="plan or asynchronously launch a teammate for a role")
    dp.add_argument("--role", default="code", help=ROLE_HELP)
    dp.add_argument(
        "--strategy", choices=config.STRATEGIES, default="", help="how to rank providers"
    )
    dp.add_argument("--worktree", action="store_true", help="start in a new Git worktree")
    dp.add_argument("--read-only", action="store_true", default=None, help="force read-only mode")
    dp.add_argument("-a", "--agent", default="", metavar="ID", help="prefer this provider")
    dp.add_argument("--model", default="", metavar="ID", help="prefer this model")
    dp.add_argument("--dry-run", action="store_true", help="check eligibility and print the plan")
    dp.add_argument("--json", action="store_true", help="print the result as JSON")
    dp.add_argument("--no-usage-commands", action="store_true", help="skip usage and plan commands")
    dp.add_argument("prompt", nargs="+", help="the task, or - to read it from stdin")

    rp = sub.add_parser("review", help="start an independent read-only review of a teammate")
    rp.add_argument("member", help="team member id, such as developer-1")
    rp.add_argument(
        "--strategy", choices=config.STRATEGIES, default="", help="how to rank providers"
    )
    rp.add_argument("--dry-run", action="store_true", help="check eligibility and print the plan")
    rp.add_argument("--json", action="store_true", help="print the result as JSON")
    rp.add_argument("--no-usage-commands", action="store_true", help="skip usage and plan commands")
    rp.add_argument("prompt", nargs="*", help="optional review instructions")

    sp = sub.add_parser("status", help="show each team member's role, provider, state and needs")
    sp.add_argument("--team", default="", metavar="ID", help="team id (when run outside a team)")
    sp.add_argument("--json", action="store_true", help="print the result as JSON")
    sp.add_argument("--no-usage-commands", action="store_true", help="skip usage and plan commands")

    res = sub.add_parser("result", help="read a teammate's state, diff summary and verified reply")
    res.add_argument("member", help="team member id, such as developer-1")
    res.add_argument("--wait", action="store_true", help="wait until the delegated turn finishes")
    res.add_argument(
        "--timeout",
        type=float,
        metavar="SECONDS",
        help=f"with --wait, give up after this long (default: {int(teams.DEFAULT_RESULT_TIMEOUT)})",
    )
    res.add_argument(
        "-i",
        "--interval",
        type=float,
        default=1.0,
        metavar="SECONDS",
        help="with --wait, how often to look (default: 1)",
    )
    res.add_argument("--team", default="", metavar="ID", help="team id (when run outside a team)")
    res.add_argument("--json", action="store_true", help="print the result as JSON")
    res.add_argument(
        "--no-usage-commands", action="store_true", help="skip usage and plan commands"
    )

    np = sub.add_parser("note", help="read or append private shared notes for a team")
    np.add_argument("--list", action="store_true", help="list saved team notes")
    np.add_argument("--team", default="", metavar="ID", help="team id (when run outside a team)")
    np.add_argument("--json", action="store_true", help="print the result as JSON")
    np.add_argument("--no-usage-commands", action="store_true", help="skip usage and plan commands")
    np.add_argument("text", nargs="*", help="note text to append, or - to read from stdin")

    ret = sub.add_parser(
        "retire",
        help="stop a finished teammate pane to free its slot while keeping its reply and worktree",
    )
    ret.add_argument("member", help="team member id, such as explorer-1")
    ret.add_argument(
        "--force", action="store_true", help="stop an active teammate before it finishes"
    )
    ret.add_argument("--json", action="store_true", help="print the result as JSON")
    ret.add_argument(
        "--no-usage-commands", action="store_true", help="skip usage and plan commands"
    )

    wp = sub.add_parser(
        "wait", help="wait until any (or all) active teammates finish or need input"
    )
    group = wp.add_mutually_exclusive_group()
    group.add_argument(
        "--any",
        dest="any_member",
        action="store_true",
        default=True,
        help="return as soon as any teammate finishes or needs input (default)",
    )
    group.add_argument(
        "--all",
        dest="any_member",
        action="store_false",
        help="wait until all active teammates finish (or one needs input)",
    )
    wp.add_argument(
        "--timeout",
        type=float,
        metavar="SECONDS",
        help=f"give up after this long (default: {int(teams.DEFAULT_RESULT_TIMEOUT)})",
    )
    wp.add_argument(
        "-i",
        "--interval",
        type=float,
        default=1.0,
        metavar="SECONDS",
        help="how often to look (default: 1)",
    )
    wp.add_argument("--team", default="", metavar="ID", help="team id (when run outside a team)")
    wp.add_argument("--json", action="store_true", help="print the result as JSON")
    wp.add_argument("--no-usage-commands", action="store_true", help="skip usage and plan commands")

    doc = sub.add_parser(
        "doctor", help="check config, tmux, caller verification, worktrees and slot headroom"
    )
    doc.add_argument("--json", action="store_true", help="print the result as JSON")
    doc.add_argument(
        "--no-usage-commands", action="store_true", help="skip usage and plan commands"
    )

    isp = sub.add_parser(
        "install-skill",
        help="install the personal caseback-team skill for Claude, Codex and Antigravity",
    )
    isp.add_argument("--json", action="store_true", help="print the result as JSON")
    return ap


def _print_team_status(st: teams.TeamStatus, *, as_json: bool) -> int:
    if as_json:
        print(dumps(st.to_dict(), indent=2))
        return 0
    slots = f"  {st.slots_used}/{st.max_agents} slots" if st.max_agents > 0 else ""
    retire = f"  ({len(st.retirable)} retirable)" if st.retirable else ""
    notes = f"  ({st.notes_count} notes)" if st.notes_count else ""
    print(f"team {st.team_id[:8]}  {_safe(st.project_cwd)}  [{st.strategy}]{slots}{retire}{notes}")
    for m in (st.lead, *st.members):
        key = m.session_key or "acquiring"
        extra = f"  needs {m.waiting_for}" if m.needs_input else ""
        branch = f"  {m.branch}" if m.branch else ""
        print(
            f"  {_safe(m.member_id):<14} {_safe(m.role):<9} {_safe(m.agent):<12} "
            f"{m.state:<9} {_safe(key)}{_safe(branch)}{_safe(extra)}"
        )
    return 0


def _print_member_result(prog: str, res: teams.MemberResult, *, as_json: bool) -> int:
    if as_json:
        print(dumps(res.to_dict(), indent=2))
        return res.exit_code
    if not res.ok:
        print(f"{prog}: {_safe(res.reason or res.status)}", file=sys.stderr)
        return res.exit_code
    if res.worktree_path or res.branch:
        loc = " · ".join(p for p in (res.branch, res.worktree_path) if p)
        print(_safe(f"worktree: {loc}"))
    if res.diff is not None and (res.diff.files or res.diff.new):
        nfiles = len(res.diff.files) + len(res.diff.new)
        print(f"diff: +{res.diff.added}/-{res.diff.removed} across {nfiles} files")
    if res.status == "done" and res.response:
        print(_safe(res.response))
    else:
        detail = f" (needs {res.waiting_for})" if res.needs_input else ""
        print(f"{_safe(res.member_id)}: {res.status}{_safe(detail)}")
    return res.exit_code


def _run_team_note(
    prog: str,
    args: argparse.Namespace,
    *,
    team: teams.TeamRecord,
    caller: teams.CallerIdentity,
    tmux: Tmux,
) -> int:
    if args.list or not args.text:
        notes = teams.read_notes(team.team_id)
        if args.json:
            print(
                dumps(
                    {
                        "schema_version": teams.SCHEMA_VERSION,
                        "ok": True,
                        "team_id": team.team_id,
                        "notes": [n.to_dict() for n in notes],
                    },
                    indent=2,
                )
            )
            return 0
        if not notes:
            print("No team notes yet.")
            return 0
        for entry in notes:
            print(f"  [{_safe(entry.author)}] {_safe(entry.text)}")
        return 0
    author = teams.caller_author(team, caller, tmux)
    note, err = teams.add_note(team.team_id, author=author, text=_read_prompt(args.text))
    if note is None:
        return _team_error(prog, "invalid_note", err, as_json=args.json)
    if args.json:
        print(
            dumps(
                {
                    "schema_version": teams.SCHEMA_VERSION,
                    "ok": True,
                    "team_id": team.team_id,
                    "note": note.to_dict(),
                },
                indent=2,
            )
        )
    else:
        print(f"[{_safe(note.author)}] {_safe(note.text)}")
    return 0


def _run_team_wait(
    prog: str,
    args: argparse.Namespace,
    *,
    team: teams.TeamRecord,
    load: ask.LoadSnapshot,
    tmux: Tmux,
    cfg: config.RoutingConfig,
) -> int:
    try:
        waited = teams.wait_for_team(
            team.team_id,
            load=load,
            tmux=tmux,
            cfg=cfg,
            any_member=args.any_member,
            timeout=args.timeout,
            interval=args.interval,
            on_status=lambda msg: print(f"{prog}: {_safe(msg)}", file=sys.stderr),
        )
    except KeyboardInterrupt:
        print(
            f"\n{prog}: stopped waiting; teammates and checkouts remain intact",
            file=sys.stderr,
        )
        return 130
    if args.json:
        print(dumps(waited.to_dict(), indent=2))
        return waited.exit_code
    if not waited.ok:
        print(f"{prog}: {_safe(waited.reason)}", file=sys.stderr)
        return waited.exit_code
    if waited.needs_input:
        print(f"needs input: {', '.join(waited.needs_input)}")
    for item in waited.completed:
        print(f"── {_safe(item.member_id)} ({item.status}) ──")
        _print_member_result(prog, item, as_json=False)
    if not waited.completed and not waited.needs_input:
        print("No active teammates.")
    return waited.exit_code


def _run_team_read(
    prog: str,
    args: argparse.Namespace,
    *,
    caller: teams.CallerIdentity,
    load: ask.LoadSnapshot,
    snap: Snapshot,
    tmux: Tmux,
    cfg: config.RoutingConfig,
) -> int:
    team, err = teams.resolve_team_for_read(caller, tmux, requested_team=args.team)
    if team is None:
        return _team_error(prog, "unknown_team", err, as_json=args.json)
    if args.action == "note":
        return _run_team_note(prog, args, team=team, caller=caller, tmux=tmux)
    if args.action == "status":
        return _print_team_status(teams.team_status(team, snap, tmux, cfg=cfg), as_json=args.json)
    if args.action == "wait":
        return _run_team_wait(prog, args, team=team, load=load, tmux=tmux, cfg=cfg)
    try:
        res = teams.member_result(
            team.team_id,
            args.member,
            load=load,
            tmux=tmux,
            wait=args.wait,
            timeout=args.timeout,
            interval=args.interval,
            on_status=lambda msg: print(f"{prog}: {_safe(msg)}", file=sys.stderr),
        )
    except KeyboardInterrupt:
        print(f"\n{prog}: stopped waiting; teammate and checkout remain intact", file=sys.stderr)
        return 130
    return _print_member_result(prog, res, as_json=args.json)


def _print_team_doctor(report: teams.TeamDoctorReport, *, as_json: bool) -> int:
    if as_json:
        print(dumps(report.to_dict(), indent=2))
        return 0 if report.ok else 1
    for check in report.checks:
        mark = "ok  " if check.ok else "FAIL"
        print(f"  {mark}  {check.name:<11} {_safe(check.detail)}")
        if check.hint:
            print(f"        {'':<11} {_safe(check.hint)}")
    return 0 if report.ok else 1


def _run_team_launch(
    prog: str,
    args: argparse.Namespace,
    *,
    caller: teams.CallerIdentity,
    agents: Sequence[Agent],
    load: ask.LoadSnapshot,
    snap: Snapshot,
    tmux: Tmux,
    cfg: config.RoutingConfig,
    now: float,
) -> int:
    lead_check = teams.verify_lead(caller, snap, tmux, cfg)
    if not lead_check.ok or lead_check.team is None:
        return _team_error(
            prog,
            lead_check.error_code or "unverified_caller",
            lead_check.reason,
            as_json=args.json,
        )
    team = lead_check.team

    def status_note(msg: str) -> None:
        print(f"{prog}: {_safe(msg)}", file=sys.stderr)

    if args.action == "task":
        return _run_task(
            args, team=team, caller=caller, agents=agents, snap=snap, tmux=tmux, cfg=cfg, load=load
        )
    if args.action == "retire":
        retired = teams.retire_member(
            team.team_id,
            args.member,
            agents=agents,
            snap=snap,
            tmux=tmux,
            force=args.force,
            now=now,
        )
        if args.json:
            print(dumps(retired.to_dict(), indent=2))
        elif not retired.ok:
            print(f"{prog}: {_safe(retired.reason)}", file=sys.stderr)
        else:
            state_note = "slot freed" if retired.slot_freed else retired.reason
            print(_safe(f"{retired.member_id} retired ({retired.status}; {state_note})"))
        return retired.exit_code
    if args.action == "delegate":
        res = teams.delegate(
            team,
            agents,
            snap,
            _read_prompt(args.prompt),
            role=args.role,
            cfg=cfg,
            tmux=tmux,
            strategy=args.strategy,
            worktree=args.worktree,
            read_only=args.read_only,
            prefer_agent=args.agent,
            prefer_model=args.model,
            dry_run=args.dry_run,
            now=now,
            approval_ui_ready=True,
            on_status=status_note,
            load_snap=load,
            load_cfg=config.load_config,
        )
    else:
        review_prompt = _read_prompt(args.prompt) if args.prompt else ""
        res = teams.review(
            team,
            args.member,
            agents,
            snap,
            cfg=cfg,
            tmux=tmux,
            prompt=review_prompt
            or "Review the changes in this checkout for bugs, edge cases and regressions.",
            strategy=args.strategy,
            dry_run=args.dry_run,
            now=now,
            approval_ui_ready=True,
            on_status=status_note,
            load_snap=load,
            load_cfg=config.load_config,
        )
    if args.json:
        print(dumps(res.to_dict(), indent=2))
    elif not res.ok:
        print(f"{prog}: {_safe(res.reason)}", file=sys.stderr)
    elif res.status == "dry_run":
        print(_safe(f"{res.agent_name} — {res.reason}"))
    else:
        print(_safe(f"{res.member_id} launched ({res.agent_name}) in tmux pane {res.pane_id}"))
    return res.exit_code


def team_command(argv: Sequence[str]) -> int:
    """`caseback team`: Lead-only cross-provider delegation, status, results and review."""
    ap = _team_parser()
    args = ap.parse_args(argv)
    if args.action == "install-skill":
        try:
            installed = [str(p) for p in teams.install_team_skill()]
        except OSError as exc:
            return _team_error(ap.prog, "install_failed", str(exc), as_json=args.json)
        if args.json:
            print(
                dumps(
                    {"schema_version": teams.SCHEMA_VERSION, "ok": True, "paths": installed},
                    indent=2,
                )
            )
        else:
            for path in installed:
                print(_safe(path))
        return 0
    if args.action != "task":
        return _team_session(ap, args)
    return _task_session(ap, args)


def _task_session(ap: argparse.ArgumentParser, args: argparse.Namespace) -> int:
    try:
        return _team_session(ap, args)
    except tasks.BoardError as exc:
        return _team_error(ap.prog, exc.code, str(exc), as_json=args.json)
    except (OSError, sqlite3.Error) as exc:
        return _team_error(ap.prog, "board_error", str(exc), as_json=args.json)
    except KeyboardInterrupt:
        return 130


def _team_session(ap: argparse.ArgumentParser, args: argparse.Namespace) -> int:
    if args.action == "result" and args.timeout is not None and not args.wait:
        ap.error("--timeout only applies with --wait")
    if args.action == "note" and args.list and args.text:
        ap.error("--list takes no note text")
    cfg = config.load_config()
    for warning in cfg.warnings:
        print(f"{ap.prog}: {config.config_path()}: {warning}", file=sys.stderr)
    if args.action in ("delegate", "review", "task", "retire") and not cfg.teams.enabled:
        return _team_error(
            ap.prog,
            "teams_disabled",
            f"teams are off until {config.config_path()} has [teams] enabled = true",
            as_json=args.json,
        )
    if args.action == "task":
        if args.operation in ("run", "retry"):
            if (args.retries or args.timeout is not None) and not args.wait:
                ap.error("--retries and --timeout require --wait")
            if args.wait and args.dry_run:
                ap.error("--wait cannot be used with --dry-run")
            if args.timeout is not None and (args.timeout < 0 or not math.isfinite(args.timeout)):
                ap.error("--timeout must be finite and non-negative")
        if args.operation in ("list", "show") and args.folder is not None:
            folder = str(Path(args.folder).resolve())
            board = tasks.read(tasks.board_path(folder))
            rows = list(board.values()) if args.operation == "list" else [tasks.get(board, args.id)]
            return _print_tasks(args, folder, rows)
    if args.action != "doctor" and shutil.which("tmux") is None:
        return _team_error(ap.prog, "no_tmux", "caseback team needs tmux", as_json=args.json)

    ns = argparse.Namespace(
        demo=False,
        all=False,
        desktop=False,
        agent=None,
        no_usage_commands=args.no_usage_commands,
    )
    agents, problems = watched_agents(ns, str(Path.home()))
    now = time.time()

    def load(at: float) -> Snapshot:
        return gather(agents, at, problems, routing=cfg)

    snap = load(now)
    tmux = Tmux()
    if shutil.which("tmux") is not None:
        tmux.refresh(snap.sessions)
    known: dict[str, str] = {}
    for agent in agents:
        known.update(agent.session_certainty())
    caller = teams.identify_caller(
        snap.sessions,
        my_pid=os.getpid(),
        env_keys=_sender_env_keys(agents),
        caller_cwd=str(Path.cwd()),
        known_sessions=known,
    )
    if args.action == "doctor":
        exe = str(Path(sys.argv[0]).resolve()) if sys.argv and Path(sys.argv[0]).exists() else ""
        report = teams.team_doctor(
            caller,
            agents,
            snap,
            tmux,
            cfg,
            cwd=str(Path.cwd()),
            executable=exe,
            now=now,
        )
        return _print_team_doctor(report, as_json=args.json)
    if args.action in ("status", "result", "note", "wait"):
        return _run_team_read(
            ap.prog, args, caller=caller, load=load, snap=snap, tmux=tmux, cfg=cfg
        )
    return _run_team_launch(
        ap.prog,
        args,
        caller=caller,
        agents=agents,
        load=load,
        snap=snap,
        tmux=tmux,
        cfg=cfg,
        now=now,
    )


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
    ap.add_argument(
        "-i", "--interval", type=float, default=2.0, metavar="SECONDS",
        help="how often to look (default: 2)",
    )  # fmt: skip
    ap.add_argument(
        "--no-usage-commands", action="store_true",
        help="skip usage and plan commands (agy usage, claude auth status)",
    )  # fmt: skip
    args = ap.parse_args(argv)
    args.demo = args.all = args.desktop = False
    agents, problems = watched_agents(args, str(Path.home()))
    named = [a for a in args.agent or [] if a in problems]
    if named:
        for a in named:
            print(f"{ap.prog}: {a}: {problems[a]}", file=sys.stderr)
        return 2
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
    _write_line(dumps(found))
    return 0


SEND_EXIT_CODES = (
    "Exits 0 once the session has taken the message (with --wait, once it has replied), 1 when "
    "it can't be sent or no reply came, 2 for a request that can't be right (send turned off, "
    "an empty message, or words that name more than one session), 124 if --timeout passes "
    "first, 130 if interrupted"
)


def send_command(argv: Sequence[str]) -> int:
    """`caseback send`: type a message into a running session in tmux, optionally wait."""
    ap = argparse.ArgumentParser(
        prog="caseback send",
        description="Type a message into a session that is already running in tmux, as if "
        "you had pasted it, once it is waiting for its next prompt. The message starts with a "
        "line saying who sent it. Off until config.toml has [send] enabled = true. "
        f"{SEND_EXIT_CODES}.",
    )
    ap.add_argument(
        "session", nargs="?", default="",
        help="which session: words from its title, folder or branch (all of them), or its "
        "key (agent:id, or the start of one); with --list, words to narrow the list",
    )  # fmt: skip
    ap.add_argument("message", nargs="*", help="the message, or - to read it from stdin")
    modes = ap.add_mutually_exclusive_group()
    modes.add_argument(
        "--history",
        action="store_true",
        help="show queued sends, delivery status and observed replies",
    )
    modes.add_argument(
        "--install-skill",
        action="store_true",
        help="install the personal caseback-send skill for Claude, Codex and Antigravity",
    )
    modes.add_argument(
        "--list", action="store_true",
        help="list the running sessions, and whether a message can be sent to each now",
    )  # fmt: skip
    ap.add_argument(
        "--queue", action="store_true",
        help="if the session is busy or waiting on you, wait until it's free, then send",
    )  # fmt: skip
    ap.add_argument("--wait", action="store_true", help="wait for its reply, and print it")
    ap.add_argument(
        "--timeout", type=float, metavar="SECONDS",
        help=f"with --wait or --queue, give up after this long "
        f"(default: {int(send.DEFAULT_TIMEOUT)})",
    )  # fmt: skip
    ap.add_argument(
        "--dry-run", action="store_true",
        help="say which session it would go to, and what would be typed; send nothing",
    )  # fmt: skip
    ap.add_argument("--json", action="store_true", help="print the result as JSON")
    ap.add_argument(
        "-i", "--interval", type=float, default=1.0, metavar="SECONDS",
        help="with --wait or --queue, how often to look (default: 1)",
    )  # fmt: skip
    ap.add_argument(
        "--no-usage-commands", action="store_true",
        help="skip usage and plan commands (agy usage, claude auth status)",
    )  # fmt: skip
    args = ap.parse_args(argv)
    if args.history or args.install_skill:
        if (
            args.session
            or args.message
            or args.wait
            or args.queue
            or args.dry_run
            or args.timeout is not None
        ):
            ap.error("history and skill installation take no session or delivery options")
        if args.install_skill:
            if args.json:
                ap.error("--install-skill takes no --json")
            try:
                for path in messaging.install_skill():
                    print(_safe(str(path)))
            except OSError as exc:
                print(f"{ap.prog}: {_safe(str(exc))}", file=sys.stderr)
                return 1
        else:
            rows = messaging.history()
            if args.json:
                print(dumps({"schema_version": send.SCHEMA_VERSION, "messages": rows}, indent=2))
            elif not rows:
                print("No saved messages. Set history = true under [send] to keep previews.")
            else:
                for row in rows:
                    print(messaging.summary(row))
                    if row["message"]:
                        print("  " + row["message"])
                    if row["response"]:
                        print("  ↳ " + row["response"])
        return 0
    if args.timeout is not None and not (args.wait or args.queue):
        ap.error("--timeout only applies with --wait or --queue")
    cfg = config.load_config()
    for warning in cfg.warnings:
        print(f"{ap.prog}: {config.config_path()}: {warning}", file=sys.stderr)
    args.demo = args.all = args.desktop = False
    args.agent = None
    agents, problems = watched_agents(args, str(Path.home()))

    def load(now: float) -> Snapshot:
        return gather(agents, now, problems)

    if args.list:
        return _send_list(ap.prog, args, load, cfg, agents)
    if not args.session:
        ap.error("say which session, and the message")
    timeout = args.timeout
    if timeout is None and (args.wait or args.queue):
        timeout = send.DEFAULT_TIMEOUT
    try:
        result = send.send(
            args.session,
            _read_prompt(args.message),
            load=load,
            cfg=cfg,
            dry_run=args.dry_run,
            wait=args.wait,
            queue=args.queue,
            timeout=timeout,
            interval=args.interval,
            on_status=lambda msg: print(f"{ap.prog}: {_safe(msg)}", file=sys.stderr),
            my_pid=os.getpid(),
            env_keys=_sender_env_keys(agents),
            terminal=sys.stdin.isatty(),
        )
    except KeyboardInterrupt:
        print(f"\n{ap.prog}: stopped", file=sys.stderr)
        return 130
    if args.json:
        print(dumps(result.to_dict(), indent=2))
    elif result.exit_code != 0:
        print(f"{ap.prog}: {_safe(result.reason)}", file=sys.stderr)
        for m in result.matches:
            print(
                f"  {_safe(m.key)}  {_safe(m.agent_name)}  {_safe(m.label)}  {_safe(m.cwd)}",
                file=sys.stderr,
            )
    elif result.status == "dry_run":
        print(_safe(result.reason))
        print(_safe(result.message))
    elif result.status == "sent":
        print(_safe(result.reason))
    else:
        print(_safe(result.response))
    return result.exit_code


def _sender_env_keys(agents: Sequence[Agent]) -> list[str]:
    """The sessions the variables agents set in the commands they run say this runs for."""
    keys = []
    for agent in agents:
        value = os.environ.get(agent.session_env, "") if agent.session_env else ""
        if value and SESSION_KEY.fullmatch(f"{agent.id}:{value}"):
            keys.append(f"{agent.id}:{value}")
    return keys


def _send_list(
    prog: str,
    args: argparse.Namespace,
    load: ask.LoadSnapshot,
    cfg: config.RoutingConfig,
    agents: Sequence[Agent],
) -> int:
    """`caseback send --list`: the running sessions, and whether each can take a message."""
    if shutil.which("tmux") is None:
        print(f"{prog}: caseback send needs tmux", file=sys.stderr)
        return 1
    snap = load(time.time())
    sender = send.sender_of(snap.sessions, os.getpid(), ancestors, _sender_env_keys(agents))
    query = " ".join([args.session, *args.message]).strip()
    rows = send.listing(snap.sessions, query, Tmux(), sender=sender, enabled=cfg.send_enabled)
    if args.json:
        print(
            dumps(
                {
                    "schema_version": send.SCHEMA_VERSION,
                    "send_enabled": cfg.send_enabled,
                    "sessions": rows,
                },
                indent=2,
            )
        )
        return 0
    if not cfg.send_enabled:
        print(f"{prog}: sending is off until {config.config_path()} has [send] enabled = true")
    if not rows:
        print("no running sessions" + (f" match {query!r}" if query else ""))
    for row in rows:
        state = "ready" if row["ready"] else _safe(row["reason"])
        print(f"{_safe(row['session_key'])}  {_safe(row['title'])}  ({_safe(row['cwd'])})")
        print(f"    {state}")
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


def reopen_command(
    agent: Agent | None, kept: restore.Kept
) -> tuple[list[str], tuple[str, ...]] | None:
    """How to pick up a session a restart ended (`u`): its agent's resume command, kept
    read-only if it was."""
    if agent is None:
        return None
    conversation = Conversation(kept.agent, kept.session_id, kept.title, kept.cwd, 0.0)
    try:
        command = agent.resume_command(conversation)
        locked = agent.read_only_args() if kept.read_only else []
    except Exception:  # a plugin's bug mustn't end the dashboard
        return None
    if not command or (kept.read_only and not locked):
        return None  # never back with more access than it had
    return ([*command, *locked], agent.env)


def dashboard(args: argparse.Namespace, argv: Sequence[str] = ()) -> int:
    home = str(Path.home())
    agents, problems = watched_agents(args, home)

    routing = config.RoutingConfig() if args.demo else config.load_config()

    def load(now: float) -> Snapshot:
        return gather(
            agents,
            now,
            problems,
            routing=None if args.watch else routing,
            background=not (args.once or args.json),
        )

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
    if routing.warnings:  # shown with the agents' problems
        more = f" (and {len(routing.warnings) - 1} more)" if len(routing.warnings) > 1 else ""
        problems["config.toml"] = routing.warnings[0] + more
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

    # what this shell has that a tmux server started elsewhere may not: where the agents
    # are, and which config.toml to read
    own_env = ("PATH",)
    extra_env = tuple(dict.fromkeys([*own_env, *(var for agent in agents for var in agent.env)]))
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
        return reopen_command(by_id.get(kept.agent), kept)

    if args.demo:
        from caseback.demo import usage_report  # noqa: PLC0415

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
        routing_config=routing,
        usage_report=usage_report if args.demo else None,
    ).run()
    return 0
