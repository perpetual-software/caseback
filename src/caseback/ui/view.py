"""Draws sessions as boxed cards under a summary header.

Rendering is a pure function of its inputs: a `Snapshot` (sessions, usage
limits and problems from every agent) and a `Context` that carries the clock,
terminal width and home folder. Nothing here reads the environment or knows
about any particular agent; that is what keeps the views reusable for every
agent and the snapshot tests stable.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, tzinfo

from caseback import __version__
from caseback.gitdiff import Changes
from caseback.model import (
    STALE_LIMITS,
    Activity,
    Session,
    Snapshot,
    Status,
    UsageLimits,
    WaitReason,
    quiet_since,
    runs_out_at,
    sort_sessions,
)
from caseback.ui import theme as t
from caseback.ui.text import (
    Painter,
    Seg,
    clean,
    duration,
    short_file,
    short_home,
    tokens,
    truncate,
    width,
)

SPARK_MINUTES = 30
TWO_COLUMNS_FROM = 160  # terminal width at which cards sit side by side
NARROW_CARD = 62  # inner card width below which sparkline moves out of the ctx row
WAIT_LABELS = {  # what a waiting session needs from you: glyph, words
    WaitReason.PERMISSION: ("⏸", "needs permission"),
    WaitReason.QUESTION: ("?", "asks you"),
    WaitReason.PLAN: ("⏸", "plan to approve"),
    WaitReason.INPUT: ("⏸", "needs you"),
}


@dataclass(frozen=True)
class TeamGroup:
    """Dashboard metadata for a Caseback team header and orphan indicators."""

    team_id: str
    label: str
    lead_key: str = ""
    pending_approvals: int = 0
    roles: Mapping[str, str] = field(default_factory=dict)  # session key -> role/member label
    slots_used: int = 0
    max_agents: int = 0
    done_occupying: int = 0
    done_keys: frozenset[str] = field(default_factory=frozenset)


@dataclass
class Context:
    now: float
    width: int
    home: str
    painter: Painter
    tick: int = 0  # animation frame
    tz: tzinfo | None = None  # None: local time
    context_window: int = 0  # --window; 0: the agent's own, else a guess
    show_agent: bool = False  # name each session's agent (set when several are on screen)
    selected: str | None = None
    expanded: set[str] = field(default_factory=set)
    done: Collection[str] = ()  # sessions seen to finish that the viewer hasn't looked at yet
    held: Sequence[str] = ()  # an order to keep (the viewer is moving around); new ones go last
    untracked: Collection[str] = ()  # running sessions with no tmux pane to jump to
    compact: bool = False  # 3-line summary cards so more sessions fit on screen
    animate: bool = True  # animate busy spinners
    filter_text: str = ""  # active live filter, shown in the header
    order_held: bool = False  # subtle cue that auto-sorting is paused while browsing
    changes: Mapping[str, Changes | None] = field(default_factory=dict)  # folder -> uncommitted
    links: Mapping[str, tuple[str, str]] = field(default_factory=dict)  # child -> (parent, role)
    parent_labels: Mapping[str, str] = field(default_factory=dict)  # session key -> clean label
    overlaps: dict[str, list[tuple[str, str]]] = field(default_factory=dict)
    delegated: Mapping[str, Sequence[tuple[Session, str]]] = field(default_factory=dict)
    session_teams: Mapping[str, str] = field(default_factory=dict)  # session key -> team id
    team_groups: Mapping[str, TeamGroup] = field(default_factory=dict)  # team id -> metadata

    def clock(self, ts: float, fmt: str) -> str:
        try:
            return datetime.fromtimestamp(ts, self.tz).strftime(fmt)
        except (ValueError, OverflowError, OSError):  # a time no clock can show, from a file
            return "--:--"


class Flex(list[Seg]):
    """A row whose segment at `give` is shortened first when the row is too long."""

    def __init__(self, segs: list[Seg], give: int) -> None:
        super().__init__(segs)
        self.give = give


Row = list[Seg]


def _fit(p: Painter, row: Row, cells: int) -> str:
    return p.fit(row, cells, flex=row.give if isinstance(row, Flex) else None)


@dataclass
class Frame:
    header: list[str]
    body: list[str]
    spans: dict[str, tuple[int, int]]  # session key -> first and last body line
    order: list[str]  # selectable session keys, top to bottom


# ── widgets ─────────────────────────────────────────────────────────────────
def gauge(fraction: float, cells: int) -> list[Seg]:
    fraction = max(0.0, min(fraction, 1.0))
    filled = round(fraction * cells)
    return [("━" * filled, t.level(fraction)), ("─" * (cells - filled), t.GAUGE_EMPTY)]


def sparkline(values: list[int]) -> list[Seg]:
    peak = max(values, default=0) or 1
    segs: list[Seg] = []
    for v in values:
        if v == 0:
            segs.append(("·", t.GAUGE_EMPTY))
            continue
        lvl = max(1, round(v / peak * (len(t.SPARK_GLYPHS) - 1)))
        segs.append((t.SPARK_GLYPHS[lvl], t.fg(t.SPARK_RAMP[lvl - 1])))
    return segs


def brand(text: str, painter: Painter) -> str:
    if not painter.color:
        return text
    if not painter.truecolor:
        return painter.paint(text, t.bold(t.ACCENT))
    (r0, g0, b0), (r1, g1, b1) = t.GRADIENT
    n = max(len(text) - 1, 1)
    out = []
    for i, ch in enumerate(text):
        r, g, b = (round(a + (z - a) * i / n) for a, z in ((r0, r1), (g0, g1), (b0, b1)))
        out.append(painter.paint(ch, f"1;38;2;{r};{g};{b}"))
    return "".join(out)


def window_for(activity: Activity, configured: int) -> int:
    """The context window to measure against: the user's (--window), where the agent
    compacts it if that's known and sooner (as Claude Code's own `/context` measures), the
    agent's own window if it reports one (Codex CLI records it; Claude Code reports it
    through caseback's status line), else a guess: Gemini models and anything past 200k
    get 1M, the rest 200k."""
    if configured > 0:
        return configured
    if activity.compacts_at > 0:
        return activity.compacts_at
    if activity.context_window > 0:
        return activity.context_window
    big = activity.peak_context_tokens > 200_000 or activity.model_id.lower().startswith("gemini")
    return 1_000_000 if big else 200_000


# ── card ────────────────────────────────────────────────────────────────────
MIN_TITLE = 12  # cells kept for a card's title before its agent's name is left out


def card(s: Session, cells: int, ctx: Context) -> list[str]:
    """One session as a box exactly `cells` wide."""
    p = ctx.painter
    colour, glyph = t.STATUS_STYLE[s.status]
    if s.status is Status.BUSY and ctx.animate:
        glyph = t.SPINNER[ctx.tick % len(t.SPINNER)]
    state = (s.raw_status or "unknown") if s.status is Status.OTHER else s.status.value
    done = is_done(s, ctx)
    if done:
        (colour, glyph), state = t.DONE_STYLE, "done"
    selected = ctx.selected == s.key
    quiet = not done and s.status in (Status.IDLE, Status.EXITED, Status.NEW, Status.OTHER)
    border = t.SELECTED if selected else t.BORDER if quiet else colour
    tl, tr, bl, br, h, v = "┏┓┗┛━┃" if selected else "╭╮╰╯─│"
    inner = cells - 4

    # ╭─ ● BUSY  title ───────────── 3m52s ─╮, or with several agents on screen
    # ╭─ ● BUSY  title ──── Claude Code ─ 3m52s ─╮
    since = f" {duration(ctx.now - s.status_since)} "
    head = f"{glyph} {state.upper()}"
    room = cells - 2 - (2 + width(head) + 1) - width(since) - 2
    agent: list[Seg] = []
    name = f" {clean(s.agent_name)} "
    if ctx.show_agent and room - width(name) - 1 >= MIN_TITLE:  # narrow: the title comes first
        agent = [(name, t.bold(t.agent_colour(s.agent))), (h, border)]
        room -= width(name) + 1
    title = truncate(clean(s.label), max(room - 1, 0))
    left = [
        (f"{tl}{h} ", border),
        (head, t.bold(colour)),
        (" ", ""),
        (title, t.bold(t.TEXT)),
        (" ", ""),
    ]
    urgent = s.status is Status.WAITING or done  # how long it has been waiting for you
    right = [*agent, (since, t.bold(colour) if urgent else t.MUTED), (f"{h}{tr}", border)]
    fill = cells - sum(width(x) for x, _ in left + right)
    top = p.join([*left, (h * max(fill, 0), border), *right])

    if ctx.compact and s.key not in ctx.expanded:
        rows = _compact_card_rows(s, ctx, colour)
    else:
        rows = _card_rows(s, inner, ctx, colour)
    shared = ctx.overlaps.get(s.key, [])
    if shared:
        expanded = s.key in ctx.expanded
        for path, peers in reversed(shared if expanded else shared[:1]):
            filename = short_home(path, ctx.home) if expanded else short_file(path, s.cwd, ctx.home)
            more = f" +{len(shared) - 1}" if not expanded and len(shared) > 1 else ""
            rows.insert(
                0,
                [
                    ("⚠ overlapping edits ", t.bold(t.WARN)),
                    (clean(filename) + more, t.TEXT),
                    (" with " + clean(peers), t.MUTED),
                ],
            )
    lines = [top]
    lines += [f"{p.paint(v, border)} {_fit(p, row, inner)} {p.paint(v, border)}" for row in rows]
    lines.append(p.paint(f"{bl}{h * (cells - 2)}{br}", border))
    return lines


def _compact_card_rows(s: Session, ctx: Context, colour: str) -> list[Row]:
    """One dense line for compact mode: where it is, context %, and what it needs/does."""
    a = s.activity
    row: list[Seg] = [(short_home(s.cwd, ctx.home), t.ACCENT)]
    if a and a.git_branch and a.git_branch != "HEAD":
        row += [(" ⎇ ", t.MUTED), (clean(a.git_branch), t.TEXT)]
    if a and a.peak_context_tokens:
        window = window_for(a, ctx.context_window)
        if window:
            frac = a.context_tokens / window
            row += [("  ", ""), (f"{frac * 100:.0f}%", t.level(frac))]
        else:
            row += [("  ", ""), (f"ctx {tokens(a.context_tokens)}", t.TEXT)]
    row += _update_segs(s)
    if s.key in ctx.untracked:
        row += [("  not in tmux", t.MUTED)]
    if s.status is Status.WAITING:
        glyph, words = WAIT_LABELS[s.waiting_for or WaitReason.INPUT]
        row += [("  ", ""), (f"{glyph} {words}", t.bold(colour))]
        detail = (a.waiting_on if a else "") or (a.last_action if a else "")
        if detail:
            row += [(" ", ""), (clean(detail), t.TEXT)]
    elif a is None:
        note = "no conversation yet" if s.status is Status.NEW else "no activity found"
        row += [("  ", ""), (note, t.MUTED)]
    elif a.last_action:
        style = t.TEXT if s.status is Status.BUSY else t.MUTED
        row += [("  ↳ ", colour), (clean(a.last_action), style)]
    elif a.last_prompt:
        row += [("  ❯ ", t.ACCENT), (clean(a.last_prompt), t.TEXT)]
    return [row]


def _update_segs(s: Session) -> list[Seg]:
    """↑ 2.1.341: a newer version of the agent is installed; restarting (R) runs it."""
    if not s.update:
        return []
    return [("  ↑ ", t.FILE), ("update" if s.update == "newer" else clean(s.update), t.FILE)]


def _card_rows(s: Session, inner: int, ctx: Context, colour: str) -> list[Row]:
    a = s.activity
    meta: list[Seg] = [(short_home(s.cwd, ctx.home), t.ACCENT)]
    if a and a.git_branch and a.git_branch != "HEAD":  # HEAD: detached, or not a repo
        meta += [("  ⎇ ", t.MUTED), (clean(a.git_branch), t.TEXT)]
    if a and a.model:
        meta += [("  ", ""), (a.model, t.TEXT)]
    if a and a.permission_mode and a.permission_mode != "default":
        meta += [("  ", ""), (a.permission_mode, t.MUTED)]
    if s.read_only and not (a and a.permission_mode == "plan"):  # "plan" says so already
        meta += [("  ", ""), ("read-only", t.MUTED)]
    if s.entrypoint and s.entrypoint not in ("cli", "terminal"):
        meta += [("  ", ""), (s.entrypoint, t.MUTED)]
    elif s.key in ctx.untracked:
        meta += [("  not in tmux", t.MUTED)]
    if s.started_at:
        meta += [("  up ", t.MUTED), (duration(ctx.now - s.started_at), t.TEXT)]
    meta += _update_segs(s)
    if a and s.status is not Status.BUSY and a.cache_expires_at > ctx.now:
        left = a.cache_expires_at - ctx.now
        meta += [("  cache warm ", t.MUTED), (duration(left), t.WARN if left < 300 else t.OK)]
    if s.key in ctx.links:
        parent_key, role = ctx.links[s.key]
        parent_name = ctx.parent_labels.get(parent_key) or parent_key.partition(":")[2][:8]
        if parent_name:
            tag = f"{role} for " if role else "for "
            meta += [("  ← ", t.MUTED), (tag + parent_name, t.MUTED)]
        elif role:
            meta += [("  ", ""), (f"[{role}]", t.MUTED)]
    rows: list[Row] = [meta]

    if a is None:
        if s.status is Status.WAITING:
            rows.append(_waiting_row(s, "", colour))
        elif s.status is Status.NEW:
            rows.append([("no conversation yet", t.MUTED)])
        else:
            rows.append([("no activity found", t.MUTED)])
        rows += _delegated_rows(ctx.delegated.get(s.key, ()))
        return rows

    # ctx ━━━━━━━───── 74k/200k     ··▂▅█▃· 30m   (each half only if the agent reports it)
    show_spark = inner >= NARROW_CARD
    spark_cells = min(SPARK_MINUTES, max(inner // 4, 10))
    spark: list[Seg] = []
    if show_spark and (a.tools or a.tool_calls_per_minute):
        spark = [*sparkline(a.sparkline(spark_cells, ctx.now)), (f" {spark_cells}m", t.MUTED)]
    if a.peak_context_tokens:
        window = window_for(a, ctx.context_window)
        if window:
            compacted = f"⇣{a.compactions} " if a.compactions else ""
            reserved = (spark_cells + 30 if spark else 20) + len(compacted)
            gauge_cells = max(inner - reserved, 8)
            ctx_row: list[Seg] = [
                ("ctx ", t.MUTED),
                *gauge(a.context_tokens / window, gauge_cells),
                (f" {tokens(a.context_tokens)}/{tokens(window)}".ljust(12), t.TEXT),
            ]
            if compacted:
                ctx_row.append((compacted, t.MUTED))
            if spark:
                ctx_row += [("   ", ""), *spark]
            rows.append(ctx_row)
        else:
            ctx_row = [("ctx ", t.MUTED), (tokens(a.context_tokens), t.TEXT)]
            if a.peak_context_tokens > a.context_tokens:
                ctx_row += [
                    (" (peak ", t.MUTED),
                    (tokens(a.peak_context_tokens), t.TEXT),
                    (")", t.MUTED),
                ]
            if spark:
                ctx_row += [("   ", ""), *spark]
            rows.append(ctx_row)
    elif a.tools or a.tool_calls_per_minute:
        cells_for_spark = min(SPARK_MINUTES, max(inner - 14, 6))
        if cells_for_spark >= 6:
            rows.append(
                [
                    ("activity ", t.MUTED),
                    *sparkline(a.sparkline(cells_for_spark, ctx.now)),
                    (f" {cells_for_spark}m", t.MUTED),
                ]
            )

    if a.last_prompt:
        ago = f"  {duration(ctx.now - a.last_prompt_at)} ago" if a.last_prompt_at else ""
        rows.append(
            Flex([("❯ ", t.bold(t.ACCENT)), (clean(a.last_prompt), t.TEXT), (ago, t.MUTED)], 1)
        )

    if s.status is Status.WAITING:
        rows.append(_waiting_row(s, a.waiting_on, colour, a.last_action))
    elif a.last_action:
        if s.status is Status.BUSY and a.last_prompt_at:
            turn = f"turn {duration(ctx.now - a.last_prompt_at)}  "
            rows.append([("↳ ", colour), (turn, t.bold(colour)), (clean(a.last_action), t.TEXT)])
        else:
            rows.append([("↳ ", colour), (clean(a.last_action), t.MUTED)])

    call, times = a.failing_again(ctx.now) if s.status is Status.BUSY else ("", 0)
    if call:
        rows.append(Flex([
            ("✗ ", t.BAD), (f"failed {times}× in 10m", t.bold(t.BAD)), (f"  {clean(call)}", t.TEXT),
        ], 2))  # fmt: skip

    quiet = quiet_since(s, ctx.now)
    if quiet:
        rows.append([
            ("… ", t.WARN), (f"quiet {duration(ctx.now - quiet)}", t.bold(t.WARN)),
            ("  nothing written since: thinking, waiting on its API, or stuck", t.MUTED),
        ])  # fmt: skip

    rows += _subagent_rows(a, ctx)
    rows += _delegated_rows(ctx.delegated.get(s.key, ()))

    resting = s.status in (Status.IDLE, Status.WAITING, Status.WATCHING, Status.EXITED)
    if resting and a.recap and a.recap_at >= a.last_turn_end - 1:
        rows.append([("⟲ ", t.RECAP), (clean(a.recap), f"{t.ITALIC};{t.RECAP}")])

    rows.append([])

    flags: list[Seg] = []
    if a.agents_running:
        n, behind = a.agents_running, a.background_agents
        text = f"⑂ {n} agent{'s' if n > 1 else ''}"
        if behind:
            text += " in the background" if behind == n else f", {behind} in the background"
        flags.append((f"{text}  ", t.bold(t.STATUS_STYLE[Status.WAITING][0])))
    # no error count: failed tests, empty greps and refused permissions are normal work.
    # The failures themselves are in the details (Space) and in --json.
    flags.append(("⚙ ", t.TOOL))
    for name, n in a.tools.most_common(6):
        flags += [(clean(name), t.TEXT), (f" {n}  ", t.TOOL)]
    if not a.tools:
        flags.append(("no tool calls yet", t.MUTED))
    rows.append(flags)

    if a.files:
        names = [short_file(f, s.cwd, ctx.home) for f in reversed(a.files)]
        n = len(names)
        rows.append(
            [
                ("✎ ", t.FILE),
                (f"{n} file{'s' if n != 1 else ''}  ", t.bold(t.FILE)),
                (clean(", ".join(names)), t.MUTED),
            ]
        )

    tok = a.tokens
    stats: list[Seg] = []
    if tok.input or tok.output or tok.cache_read or tok.cache_write:
        stats.append(("Σ ", t.TOKENS))
        if tok.output:
            stats += [("out ", t.MUTED), (tokens(tok.output), t.TEXT), ("  ", "")]
        elif tok.input:
            stats += [("in ", t.MUTED), (tokens(tok.input), t.TEXT), ("  ", "")]
        if tok.cache_read or tok.cache_write:
            stats.append(("cache: ", t.MUTED))
            cache_parts: list[list[Seg]] = []
            if tok.cache_read:
                cache_parts.append([("read ", t.MUTED), (tokens(tok.cache_read), t.TEXT)])
            if tok.cache_write:
                cache_parts.append([("write ", t.MUTED), (tokens(tok.cache_write), t.TEXT)])
            for i, part in enumerate(cache_parts):
                if i:
                    stats.append((", ", t.MUTED))
                stats += part
            stats.append(("  ", ""))
        elif tok.output and tok.input:
            stats += [("in ", t.MUTED), (tokens(tok.input), t.TEXT), ("  ", "")]
    if a.turn_durations_ms:
        turns = a.turn_durations_ms
        avg = sum(turns) / len(turns) / 1000
        stats += [
            ("turns ", t.MUTED), (str(len(turns)), t.TEXT),
            ("  avg ", t.MUTED), (duration(avg), t.TEXT),
            ("  last ", t.MUTED), (duration(turns[-1] / 1000), t.TEXT),
        ]  # fmt: skip
    if stats:
        rows.append(stats)

    if s.key in ctx.expanded:
        rows += _expanded_rows(s, a, ctx)
    return rows


def _waiting_row(s: Session, waiting_on: str, colour: str, last_action: str = "") -> Row:
    """What it needs, and the call or question if the agent has recorded it yet.

    Claude Code writes a call to its transcript only once it is answered, so the
    last thing the session did is often the best context there is.
    """
    glyph, words = WAIT_LABELS[s.waiting_for or WaitReason.INPUT]
    row: Row = [(f"{glyph} {words}  ", t.bold(colour))]
    if waiting_on:
        row.append((clean(waiting_on), t.TEXT))
    elif last_action:
        row += [("after ", t.MUTED), (clean(last_action), t.MUTED)]
    return row


MAX_SUBAGENT_ROWS = 3


def _subagent_rows(a: Activity, ctx: Context) -> list[Row]:
    """A row for each running sub-agent: what kind it is, its model, how full its
    context is, its tool calls, how long it has run, and what it was asked; past
    three, how many more."""
    rows: list[Row] = []
    colour = t.STATUS_STYLE[Status.WAITING][0]
    for sub in a.subagents[:MAX_SUBAGENT_ROWS]:
        row: list[Seg] = [("⑂ ", colour)]
        if sub.kind:
            row.append((clean(sub.kind), t.bold(colour)))
        details = [clean(sub.model)] if sub.model else []
        if sub.context_tokens:
            details.append(f"ctx {tokens(sub.context_tokens)}")
        if sub.tool_calls:
            details.append(f"⚙ {sub.tool_calls}")
        if sub.started_at:
            details.append(duration(ctx.now - sub.started_at))
        if details:  # the figures first: the description is the one to cut short
            row.append((("  " if sub.kind else "") + "  ".join(details), t.MUTED))
        row.append(("  " + (clean(sub.description) or "sub-agent"), t.TEXT))
        rows.append(row)
    if len(a.subagents) > MAX_SUBAGENT_ROWS:
        rows.append([("⑂ ", colour), (f"+{len(a.subagents) - MAX_SUBAGENT_ROWS} more", t.MUTED)])
    return rows


def _delegated_rows(children: Sequence[tuple[Session, str]]) -> list[Row]:
    """Cross-provider sessions delegated by this parent (`@caseback-parent`), shown like
    sub-agent rows on the parent card."""
    rows: list[Row] = []
    colour = t.STATUS_STYLE[Status.WAITING][0]
    for child, role in children[:MAX_SUBAGENT_ROWS]:
        row: list[Seg] = [("⑂ ", colour)]
        if role:
            row.append((clean(role), t.bold(colour)))
        details = [clean(child.agent_name), child.status.value]
        row.append((("  " if role else "") + "  ".join(details), t.MUTED))
        row.append(("  " + clean(child.label), t.TEXT))
        rows.append(row)
    if len(children) > MAX_SUBAGENT_ROWS:
        rows.append([("⑂ ", colour), (f"+{len(children) - MAX_SUBAGENT_ROWS} more", t.MUTED)])
    return rows


def _changes_row(changes: Changes) -> Row:
    """What the folder has changed and not committed, all told."""
    if not changes.files and not changes.new:
        return [("nothing uncommitted", t.MUTED)]
    n = len(changes.files)
    row: Row = [("uncommitted  ", t.bold(t.MUTED))]
    if n:
        row += [
            (f"{n} file{'s' if n != 1 else ''}  ", t.TEXT),
            (f"+{changes.added}", t.OK), (" ", ""), (f"−{changes.removed}", t.BAD),
        ]  # fmt: skip
    if changes.new:
        row.append((f"{'  ·  ' if n else ''}{len(changes.new)} new", t.TEXT))
    return row


def _file_change(changes: Changes, path: str) -> Row:
    """An edited file's lines added and removed since the last commit."""
    if path in changes.new:
        return [("  new", t.OK)]
    found = changes.files.get(path)
    if found is None:  # committed, ignored, or outside the folder: git can't say here
        return []
    return [("  ", ""), (f"+{found[0]}", t.OK), (" ", ""), (f"−{found[1]}", t.BAD)]


def is_done(s: Session, ctx: Context) -> bool:
    return s.status is Status.IDLE and s.key in ctx.done


def _expanded_rows(s: Session, a: Activity, ctx: Context) -> list[Row]:
    rows: list[Row] = []
    changes = ctx.changes.get(s.cwd)
    if changes is not None:
        rows += [[], _changes_row(changes)]
    if a.files:
        rows += [[], [("files, most recent first", t.bold(t.MUTED))]]
        inside = s.cwd.rstrip("/") + "/" if s.cwd else None
        for f in list(reversed(a.files))[:10]:
            shown = f.removeprefix(inside) if inside else f
            row: Row = [("    ✎ ", t.FILE), (short_home(shown, ctx.home), t.TEXT)]
            if changes is not None:
                row += _file_change(changes, shown)
            rows.append(row)
    rows += [[], [("recent", t.bold(t.MUTED))]]
    for event in reversed(a.recent):
        glyph, colour = t.EVENT_STYLE.get(event.kind, ("·", t.MUTED))
        when = ctx.clock(event.at, "%H:%M:%S") if event.at else "--:--:--"
        text_style = t.MUTED if event.kind == "said" else t.TEXT
        rows.append(
            [(f"    {when} ", t.MUTED), (f"{glyph} ", colour), (clean(event.text), text_style)]
        )
    version = f" {s.version}" if s.version else ""
    ids = [f"{s.agent_name}{version}", f"session {s.session_id}" if s.session_id else ""]
    ids.append(f"pid {s.pid}" if s.pid else "")
    rows.append([("    " + " · ".join(i for i in ids if i), t.MUTED)])
    return rows


# ── header ──────────────────────────────────────────────────────────────────
def _segs_width(segs: list[Seg]) -> int:
    return sum(width(text) for text, _ in segs)


def _limit_window_segs(
    w_label: str,
    used_percent: float,
    resets_at: float,
    ctx: Context,
    *,
    mode: str,
    label_w: int,
    pct_w: int,
    runs_out: float = 0.0,
) -> list[Seg]:
    """One window cell in a usage-limits row (`full`, `medium`, or `tight`)."""
    pad_label = " " * max(label_w - width(w_label), 0)
    segs: list[Seg] = [(f"{w_label}{pad_label} ", t.bold(t.TEXT))]
    if resets_at and resets_at <= ctx.now:
        if mode == "full":
            segs += [("reset ✓", t.bold(t.OK)), (f" (was {used_percent:.0f}%)", t.MUTED)]
        elif mode == "medium":
            segs.append(("reset ✓", t.bold(t.OK)))
        else:
            segs.append(("✓", t.bold(t.OK)))
        return segs
    pct_text = f"{used_percent:.0f}%".rjust(pct_w)
    pct_style = t.bold(t.level(used_percent / 100))
    if mode == "full":
        segs += gauge(used_percent / 100, 10)
        segs.append((f" {pct_text}", pct_style))
        if resets_at:
            segs += [
                ("  ↻ ", t.MUTED),
                (_when(resets_at, ctx), t.TEXT),
                (f" ({duration(resets_at - ctx.now)})", t.MUTED),
            ]
        if runs_out:
            segs.append((f"  ⚠ runs out ~{_when(runs_out, ctx)}", t.bold(t.WARN)))
    elif mode == "medium":
        segs.append((pct_text, pct_style))
        if resets_at:
            segs.append((f" ↻{duration(resets_at - ctx.now)}", t.MUTED))
        if runs_out:
            segs.append((f" ⚠out ~{_when(runs_out, ctx)}", t.bold(t.WARN)))
    else:
        segs.append((pct_text, pct_style))
    return segs


def _limits_rows(
    all_limits: Sequence[UsageLimits], ctx: Context, max_cells: int
) -> list[list[Seg]]:
    """Format every agent's usage limits as aligned columns across rows."""
    if not all_limits:
        return []
    name_w = max(
        (width(clean(lim.agent_name)) if ctx.show_agent else width("plan")) for lim in all_limits
    )
    plan_w = max(width(clean(lim.plan)) for lim in all_limits)
    max_cols = max(len(lim.windows) for lim in all_limits)
    label_ws = [
        max(
            (width(clean(lim.windows[i].label)) for lim in all_limits if i < len(lim.windows)),
            default=0,
        )
        for i in range(max_cols)
    ]
    pct_ws = [
        max(
            (
                len(f"{lim.windows[i].used_percent:.0f}%")
                for lim in all_limits
                if i < len(lim.windows)
            ),
            default=0,
        )
        for i in range(max_cols)
    ]

    def build_mode(mode: str, forecast: bool, plans: bool) -> list[list[Seg]]:
        gap = "   " if mode == "full" else "  "
        # First build every window cell so we know each column's width across all rows
        grid: list[list[list[Seg]]] = []
        for lim in all_limits:
            row_cells = [
                _limit_window_segs(
                    clean(w.label),
                    w.used_percent,
                    w.resets_at,
                    ctx,
                    mode=mode,
                    label_w=label_ws[i],
                    pct_w=pct_ws[i],
                    runs_out=runs_out_at(w, lim.captured_at, ctx.now) if forecast else 0.0,
                )
                for i, w in enumerate(lim.windows)
            ]
            grid.append(row_cells)
        col_ws = [
            max((_segs_width(r[i]) for r in grid if i < len(r)), default=0) for i in range(max_cols)
        ]
        rows: list[list[Seg]] = []
        for lim, row_cells in zip(all_limits, grid, strict=True):
            if ctx.show_agent:
                agent_text = clean(lim.agent_name)
                pad = " " * max(name_w - width(agent_text), 0)
                segs: list[Seg] = [
                    ("◷ ", t.bold(t.fg(222))),
                    (agent_text, t.bold(t.agent_colour(lim.agent))),
                    (pad, ""),
                ]
            else:
                segs = [("◷ plan", t.bold(t.fg(222)))]
            if plans:
                plan = clean(lim.plan)
                segs.append(("  " + plan + " " * (plan_w - width(plan)), t.TEXT))
            note: list[Seg] = []
            stale = ctx.now - lim.captured_at
            if stale > STALE_LIMITS:  # old figures mustn't pass for current ones
                ago = duration(stale)
                note = [
                    (f"{gap}{ago} old" if mode == "tight" else f"{gap}as of {ago} ago", t.MUTED)
                ]
            cells: list[list[Seg]] = []
            for i, cell in enumerate(row_cells):
                padded = [(gap, ""), *cell]
                if i < len(row_cells) - 1 and col_ws[i] > _segs_width(cell):
                    padded.append((" " * (col_ws[i] - _segs_width(cell)), ""))
                cells.append(padded)
            if mode == "tight":  # the last resort: leave windows out, and say so
                more = [(f"{gap}…", t.MUTED)]
                while (
                    len(cells) > 1
                    and _segs_width(segs + [x for c in cells for x in c] + more + note) > max_cells
                ):
                    cells.pop()
                if len(cells) < len(row_cells):
                    note = more + note
            segs += [x for c in cells for x in c] + note
            rows.append(segs)
        return rows

    # the forecast gives way before the gauges and reset times do
    for mode, forecast in (("full", True), ("full", False), ("medium", True), ("medium", False),
                           ("tight", False)):  # fmt: skip
        for plans in (True, False) if plan_w and mode != "tight" else (False,):
            built = build_mode(mode, forecast, plans)
            if max(_segs_width(r) for r in built) <= max_cells or mode == "tight":
                return built
    return []


def _when(ts: float, ctx: Context) -> str:
    """'14:05' today, 'tomorrow 09:00', or 'Sat 22:30'."""
    try:
        then = datetime.fromtimestamp(ts, ctx.tz)
        days = (then.date() - datetime.fromtimestamp(ctx.now, ctx.tz).date()).days
    except (ValueError, OverflowError, OSError):  # a time no clock can show, from a file
        return "--:--"
    day = "" if days == 0 else "tomorrow " if days == 1 else then.strftime("%a ")
    return f"{day}{then:%H:%M}"


def _status_summary(
    sessions: list[Session], done: int, counts: Counter[Status], ctx: Context, *, compact: bool
) -> list[Seg]:
    if not sessions:
        return [("no running sessions", t.MUTED)]
    status: list[Seg] = []
    waiting = [s.status_since for s in sessions if s.status is Status.WAITING]
    if waiting:
        colour, glyph = t.STATUS_STYLE[Status.WAITING]
        wait_age = duration(ctx.now - min(waiting))
        if compact:
            status += [(f"{glyph} {len(waiting)}", t.bold(colour)), (f" ({wait_age})  ", t.MUTED)]
        else:
            status += [
                (f"{glyph} {len(waiting)}", t.bold(colour)),
                (" need you · ", t.MUTED),
                (f"longest {wait_age}", t.bold(colour)),
                ("  ", ""),
            ]
    if done:
        colour, glyph = t.DONE_STYLE
        status += [(f"{glyph} {done}", t.bold(colour)), (" " if compact else " done  ", t.MUTED)]
    for st in Status:
        if counts[st] and st is not Status.WAITING:
            colour, glyph = t.STATUS_STYLE[st]
            tail = "  " if compact else f" {st.value}  "
            status += [(f"{glyph} {counts[st]}", t.bold(colour)), (tail, t.MUTED)]
    return status


def header(snap: Snapshot, ctx: Context) -> list[str]:
    p = ctx.painter
    sessions = snap.sessions
    done = sum(1 for s in sessions if is_done(s, ctx))
    counts = Counter(s.status for s in sessions)
    counts[Status.IDLE] -= done
    clock = ctx.clock(ctx.now, "%H:%M:%S")
    title = f" {brand('caseback', p)} {p.paint(__version__, t.MUTED)}   "
    room = max(ctx.width - width(title) - len(clock) - 2, 0)
    status = _status_summary(sessions, done, counts, ctx, compact=False)
    if _segs_width(status) > room:
        status = _status_summary(sessions, done, counts, ctx, compact=True)
    line1 = title + p.fit(status, room) + " " + p.paint(clock, t.MUTED) + " "

    acts = [s.activity for s in sessions if s.activity]
    out_tok = tokens(sum(a.tokens.output for a in acts))
    tool_total = str(sum(sum(a.tools.values()) for a in acts))
    file_total = str(sum(len(a.files) for a in acts))
    totals: list[Seg] = [
        ("out ", t.MUTED), (out_tok, t.TEXT),
        ("   tools ", t.MUTED), (tool_total, t.TEXT),
        ("   files edited ", t.MUTED), (file_total, t.TEXT),
    ]  # fmt: skip
    watching_segs: list[Seg] = []
    if snap.watching:
        watching_segs.append(("   watching ", t.MUTED))
        for i, (agent, name) in enumerate(snap.watching_agents):
            colour = t.agent_colour(agent) if len(snap.watching) > 1 else t.TEXT
            watching_segs += [(", " if i else "", t.MUTED), (name, colour)]
    else:
        watching_segs += [("   no supported agents found on this machine", t.WARN)]
    full_totals = totals + watching_segs
    if _segs_width(full_totals) <= ctx.width - 1:
        shown_totals = full_totals
    else:
        short_totals: list[Seg] = [
            ("out ", t.MUTED), (out_tok, t.TEXT),
            ("  tools ", t.MUTED), (tool_total, t.TEXT),
            ("  files ", t.MUTED), (file_total, t.TEXT),
        ]  # fmt: skip
        shown_totals = (
            short_totals + watching_segs
            if _segs_width(short_totals + watching_segs) <= ctx.width - 1 or not snap.watching
            else short_totals
        )
    if ctx.filter_text:
        shown_totals = [
            ("filter ", t.MUTED),
            (clean(ctx.filter_text), t.bold(t.ACCENT)),
            ("   ", ""),
            *shown_totals,
        ]
    elif ctx.order_held:
        shown_totals = [*shown_totals, ("   (order held)", t.MUTED)]
    lines = [line1, " " + p.fit(shown_totals, ctx.width - 1)]
    for limit_row in _limits_rows(snap.limits, ctx, ctx.width - 1):
        lines.append(" " + p.fit(limit_row, ctx.width - 1))
    for name, problem in snap.problems.items():
        lines.append(" " + p.fit([("⚠ ", t.ERROR), (f"{name}: ", t.bold(t.ERROR)),
                                  (problem, t.TEXT)], ctx.width - 1))  # fmt: skip
    lines.append(" " * ctx.width)
    return lines


def _render_cards_grid(
    sessions: list[Session],
    ctx: Context,
    body: list[str],
    spans: dict[str, tuple[int, int]],
    order: list[str],
) -> None:
    columns = 2 if ctx.width >= TWO_COLUMNS_FROM and len(sessions) > 1 else 1
    gap = 2
    cell = (ctx.width - gap * (columns - 1)) // columns
    for i in range(0, len(sessions), columns):
        group = sessions[i : i + columns]
        cards = [card(s, cell, ctx) for s in group]
        tallest = max(len(c) for c in cards)
        for s, lines in zip(group, cards, strict=True):
            spans[s.key] = (len(body), len(body) + len(lines) - 1)
            order.append(s.key)
            lines.extend([" " * cell] * (tallest - len(lines)))  # level the shorter card
        for row in zip(*cards, strict=True):
            line = (" " * gap).join(row)
            body.append(line + " " * (ctx.width - width(line)))


def _team_header_line(
    team_id: str,
    lead: Session | None,
    members: list[Session],
    ctx: Context,
) -> str:
    p = ctx.painter
    info = ctx.team_groups.get(team_id)
    all_members = ([lead] if lead is not None else []) + members
    total_out = sum(s.activity.tokens.output for s in all_members if s.activity)
    label = (
        clean(info.label)
        if info and info.label
        else (clean(lead.label) if lead is not None else team_id[:8])
    )
    count = len(all_members)
    unit = "agent" if count == 1 else "agents"
    slot_text = (
        f"{info.slots_used}/{info.max_agents} slots"
        if info and info.max_agents > 0
        else f"{count} {unit}"
    )
    segs: list[Seg] = [
        ("▼ TEAM  ", t.bold(t.ACCENT)),
        (label, t.bold(t.TEXT)),
        (f" · {slot_text} · {tokens(total_out)} out", t.MUTED),
    ]
    if info and info.done_occupying > 0:
        segs.append((f" · {info.done_occupying} done", t.OK))
    if info and info.pending_approvals > 0:
        n = info.pending_approvals
        segs.append((f" · ◆ {n} approval pending (A)", t.bold(t.WARN)))
    done_keys = info.done_keys if info else frozenset()
    alive_children = [s for s in members if s.alive]
    active_children = [
        s
        for s in alive_children
        if s.status in (Status.BUSY, Status.WATCHING, Status.WAITING)
        and not (s.key in done_keys and s.status is Status.WAITING)
    ]
    if (lead is None or not lead.alive) and alive_children:
        n = len(alive_children)
        segs.append(
            (
                f" · ⚠ Lead exited · {n} surviving teammate{'s' if n != 1 else ''}",
                t.bold(t.WARN),
            )
        )
    elif lead is not None and lead.status is Status.IDLE and active_children:
        n = len(active_children)
        segs.append(
            (
                f" · Lead idle · {n} active teammate{'s' if n != 1 else ''}",
                t.ACCENT,
            )
        )
    line = " " + p.fit(segs, max(ctx.width - 1, 10))
    return line + " " * max(ctx.width - width(line), 0)


def _render_team_block(
    team_id: str,
    grouped: list[Session],
    ctx: Context,
    *,
    body: list[str],
    spans: dict[str, tuple[int, int]],
    order: list[str],
) -> None:
    p = ctx.painter
    info = ctx.team_groups.get(team_id)
    lead_key = info.lead_key if info else ""
    lead = next(
        (
            s
            for s in grouped
            if (lead_key and s.key == lead_key)
            or (not lead_key and not ctx.links.get(s.key, ("", ""))[0])
        ),
        None,
    )
    members = [s for s in grouped if s is not lead]
    body.append(_team_header_line(team_id, lead, members, ctx))
    if lead is not None:
        lines = card(lead, ctx.width, ctx)
        spans[lead.key] = (len(body), len(body) + len(lines) - 1)
        order.append(lead.key)
        for line in lines:
            body.append(line + " " * max(ctx.width - width(line), 0))
    indent = 3
    child_width = max(ctx.width - indent, 20)
    for idx, child in enumerate(members):
        last_child = idx == len(members) - 1
        head_prefix = p.paint("└─ " if last_child else "├─ ", t.BORDER)
        cont_prefix = p.paint("   " if last_child else "│  ", t.BORDER)
        lines = card(child, child_width, ctx)
        spans[child.key] = (len(body), len(body) + len(lines) - 1)
        order.append(child.key)
        for row_i, line in enumerate(lines):
            pref = head_prefix if row_i == 0 else cont_prefix
            full = pref + line
            body.append(full + " " * max(ctx.width - width(full), 0))


# ── frame ───────────────────────────────────────────────────────────────────
def build(snap: Snapshot, ctx: Context, *, unfiltered: Snapshot | None = None) -> Frame:
    # A filter hides cards, but an editor out of view can still overwrite this file.
    source = unfiltered or snap
    labels = {s.key: s.label for s in source.sessions}
    ctx.overlaps = {}
    for path, keys in source.edit_overlaps().items():
        for key in keys:
            peers = ", ".join(labels[other] for other in keys if other != key)
            ctx.overlaps.setdefault(key, []).append((path, peers))
    sessions = sort_sessions(snap.sessions, ctx.done)
    if ctx.held:
        place = {key: i for i, key in enumerate(ctx.held)}
        sessions.sort(key=lambda s: place.get(s.key, len(place)))  # stable: new ones keep rank
    names = {s.agent_name for s in sessions} | {lim.agent_name for lim in snap.limits}
    ctx.show_agent = ctx.show_agent or len(names) > 1
    if ctx.links:
        ctx.parent_labels = {s.key: clean(s.label) for s in sessions}
        by_parent: dict[str, list[tuple[Session, str]]] = {}
        for s in sessions:
            if s.alive and s.key in ctx.links:
                parent_key, role = ctx.links[s.key]
                if parent_key and parent_key != s.key:
                    by_parent.setdefault(parent_key, []).append((s, role))
        ctx.delegated = by_parent
    body: list[str] = []
    spans: dict[str, tuple[int, int]] = {}
    order: list[str] = []
    if not ctx.session_teams:
        _render_cards_grid(sessions, ctx, body, spans, order)
        return Frame(header(snap, ctx), body, spans, order)

    team_buckets: dict[str, list[Session]] = {}
    team_order: list[str] = []
    solo: list[Session] = []
    for s in sessions:
        tid = ctx.session_teams.get(s.key, "")
        if tid:
            if tid not in team_buckets:
                team_order.append(tid)
                team_buckets[tid] = []
            team_buckets[tid].append(s)
        else:
            solo.append(s)
    for tid in team_order:
        _render_team_block(tid, team_buckets[tid], ctx, body=body, spans=spans, order=order)
    if solo:
        _render_cards_grid(solo, ctx, body, spans, order)
    return Frame(header(snap, ctx), body, spans, order)


def render(snap: Snapshot, ctx: Context) -> str:
    frame = build(snap, ctx)
    return "\n".join(line.rstrip() for line in frame.header + frame.body)
