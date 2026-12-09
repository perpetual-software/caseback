"""Draws sessions as boxed cards under a summary header.

Rendering is a pure function of its inputs: a `Snapshot` (sessions, usage
limits and problems from every agent) and a `Context` that carries the clock,
terminal width and home folder. Nothing here reads the environment or knows
about any particular agent; that is what keeps the views reusable for every
agent and the snapshot tests stable.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
from datetime import datetime, tzinfo

from caseback import __version__
from caseback.model import (
    Activity,
    Session,
    Snapshot,
    Status,
    UsageLimits,
    WaitReason,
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
TWO_COLUMNS_FROM = 190  # terminal width at which cards sit side by side
STALE_LIMITS = 15 * 60
WAIT_LABELS = {  # what a waiting session needs from you: glyph, words
    WaitReason.PERMISSION: ("⏸", "needs permission"),
    WaitReason.QUESTION: ("?", "asks you"),
    WaitReason.PLAN: ("⏸", "plan to approve"),
    WaitReason.INPUT: ("⏸", "needs you"),
}


@dataclass
class Context:
    now: float
    width: int
    home: str
    painter: Painter
    tick: int = 0  # animation frame
    tz: tzinfo | None = None  # None: local time
    context_window: int = 0  # 0: what the agent reports, else a guess from the peak seen
    show_agent: bool = False  # name each session's agent (set when several are on screen)
    selected: str | None = None
    expanded: set[str] = field(default_factory=set)
    done: Collection[str] = ()  # sessions seen to finish that the viewer hasn't looked at yet
    held: Sequence[str] = ()  # an order to keep (the viewer is moving around); new ones go last
    untracked: Collection[str] = ()  # running sessions with no tmux pane to jump to

    def clock(self, ts: float, fmt: str) -> str:
        return datetime.fromtimestamp(ts, self.tz).strftime(fmt)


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
    """The context window to measure against: the user's, the agent's, or a guess."""
    if configured:
        return configured
    if activity.context_window:
        return activity.context_window
    return 1_000_000 if activity.peak_context_tokens > 200_000 else 200_000


# ── card ────────────────────────────────────────────────────────────────────
MIN_TITLE = 12  # cells kept for a card's title before its agent's name is left out


def card(s: Session, cells: int, ctx: Context) -> list[str]:
    """One session as a box exactly `cells` wide."""
    p = ctx.painter
    colour, glyph = t.STATUS_STYLE[s.status]
    if s.status is Status.BUSY:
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

    rows = _card_rows(s, inner, ctx, colour)
    lines = [top]
    lines += [f"{p.paint(v, border)} {_fit(p, row, inner)} {p.paint(v, border)}" for row in rows]
    lines.append(p.paint(f"{bl}{h * (cells - 2)}{br}", border))
    return lines


def _card_rows(s: Session, inner: int, ctx: Context, colour: str) -> list[Row]:
    a = s.activity
    meta: list[Seg] = [(short_home(s.cwd, ctx.home), t.ACCENT)]
    if a and a.git_branch and a.git_branch != "HEAD":  # HEAD: detached, or not a repo
        meta += [("  ⎇ ", t.MUTED), (clean(a.git_branch), t.TEXT)]
    if a and a.model:
        meta += [("  ", ""), (a.model, t.TEXT)]
    if a and a.permission_mode and a.permission_mode != "default":
        meta += [("  ", ""), (a.permission_mode, t.MUTED)]
    if s.entrypoint and s.entrypoint not in ("cli", "terminal"):
        meta += [("  ", ""), (s.entrypoint, t.MUTED)]
    elif s.key in ctx.untracked:
        meta += [("  not in tmux", t.MUTED)]
    if s.started_at:
        meta += [("  up ", t.MUTED), (duration(ctx.now - s.started_at), t.TEXT)]
    rows: list[Row] = [meta]

    if a is None:
        if s.status is Status.WAITING:
            rows.append(_waiting_row(s, "", colour))
        elif s.status is Status.NEW:
            rows.append([("no conversation yet", t.MUTED)])
        else:
            rows.append([("no activity found", t.MUTED)])
        return rows

    # ctx ━━━━━━━───── 74k/200k     ··▂▅█▃· 30m   (each half only if the agent reports it)
    spark_cells = min(SPARK_MINUTES, max(inner // 4, 10))
    spark: list[Seg] = []
    if a.tools or a.tool_calls_per_minute:
        spark = [*sparkline(a.sparkline(spark_cells, ctx.now)), (f" {spark_cells}m", t.MUTED)]
    if a.peak_context_tokens:
        window = window_for(a, ctx.context_window)
        gauge_cells = max(inner - spark_cells - 30, 8)
        rows.append(
            [
                ("ctx ", t.MUTED),
                *gauge(a.context_tokens / window, gauge_cells),
                (f" {tokens(a.context_tokens)}/{tokens(window)}".ljust(12), t.TEXT),
                ("   ", ""),
                *spark,
            ]
        )
    elif spark:
        rows.append([("activity ", t.MUTED), *spark])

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
    flags.append((f"✗ {a.errors} err", t.ERROR if a.errors else t.MUTED))
    flags.append(("  ⚙ ", t.TOOL))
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
    if tok.output or tok.cache_read or tok.cache_write:
        stats += [
            ("Σ ", t.TOKENS), ("out ", t.MUTED), (tokens(tok.output), t.TEXT),
            ("  cache ", t.MUTED), (tokens(tok.cache_read), t.TEXT), (" read ", t.MUTED),
            (tokens(tok.cache_write), t.TEXT), (" write  ", t.MUTED),
        ]  # fmt: skip
    if a.turn_durations_ms:
        turns = a.turn_durations_ms
        avg = sum(turns) / len(turns) / 1000
        stats += [
            ("turns ", t.MUTED), (str(len(turns)), t.TEXT),
            (" avg ", t.MUTED), (duration(avg), t.TEXT),
            (" last ", t.MUTED), (duration(turns[-1] / 1000), t.TEXT),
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


def is_done(s: Session, ctx: Context) -> bool:
    return s.status is Status.IDLE and s.key in ctx.done


def _expanded_rows(s: Session, a: Activity, ctx: Context) -> list[Row]:
    rows: list[Row] = []
    if a.files:
        rows += [[], [("files, most recent first", t.bold(t.MUTED))]]
        inside = s.cwd.rstrip("/") + "/" if s.cwd else None
        for f in list(reversed(a.files))[:10]:
            shown = f.removeprefix(inside) if inside else f
            rows.append([("    ✎ ", t.FILE), (short_home(shown, ctx.home), t.TEXT)])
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
def _limits_row(limits: UsageLimits, ctx: Context) -> list[Seg]:
    if ctx.show_agent:
        segs: list[Seg] = [
            ("◷ ", t.bold(t.fg(222))),
            (limits.agent_name, t.bold(t.agent_colour(limits.agent))),
        ]
    else:
        segs = [("◷ plan", t.bold(t.fg(222)))]
    for w in limits.windows:
        segs.append((f"   {w.label} ", t.bold(t.TEXT)))
        if w.resets_at and w.resets_at <= ctx.now:
            # the window rolled over since the snapshot; the next reply refreshes it
            segs += [("reset ✓", t.bold(t.OK)), (f" (was {w.used_percent:.0f}%)", t.MUTED)]
            continue
        segs += gauge(w.used_percent / 100, 10)
        segs.append((f" {w.used_percent:.0f}%", t.bold(t.level(w.used_percent / 100))))
        if w.resets_at:
            segs += [("  ↻ ", t.MUTED), (_when(w.resets_at, ctx), t.TEXT),
                     (f" ({duration(w.resets_at - ctx.now)})", t.MUTED)]  # fmt: skip
    stale = ctx.now - limits.captured_at
    if stale > STALE_LIMITS:
        segs.append((f"   as of {duration(stale)} ago", t.MUTED))
    return segs


def _when(ts: float, ctx: Context) -> str:
    """'14:05' today, 'tomorrow 09:00', or 'Sat 22:30'."""
    then = datetime.fromtimestamp(ts, ctx.tz)
    days = (then.date() - datetime.fromtimestamp(ctx.now, ctx.tz).date()).days
    day = "" if days == 0 else "tomorrow " if days == 1 else then.strftime("%a ")
    return f"{day}{then:%H:%M}"


def header(snap: Snapshot, ctx: Context) -> list[str]:
    p = ctx.painter
    sessions = snap.sessions
    done = sum(1 for s in sessions if is_done(s, ctx))
    counts = Counter(s.status for s in sessions)
    counts[Status.IDLE] -= done
    status: list[Seg] = []
    waiting = [s.status_since for s in sessions if s.status is Status.WAITING]
    if waiting:
        colour, glyph = t.STATUS_STYLE[Status.WAITING]
        status += [
            (f"{glyph} {len(waiting)}", t.bold(colour)),
            (" need you · ", t.MUTED),
            (f"longest {duration(ctx.now - min(waiting))}", t.bold(colour)),
            ("  ", ""),
        ]
    if done:
        colour, glyph = t.DONE_STYLE
        status += [(f"{glyph} {done}", t.bold(colour)), (" done  ", t.MUTED)]
    for st in Status:
        if counts[st] and st is not Status.WAITING:
            colour, glyph = t.STATUS_STYLE[st]
            status += [(f"{glyph} {counts[st]}", t.bold(colour)), (f" {st.value}  ", t.MUTED)]
    if not sessions:
        status = [("no running sessions", t.MUTED)]
    clock = ctx.clock(ctx.now, "%H:%M:%S")
    title = f" {brand('caseback', p)} {p.paint(__version__, t.MUTED)}   "
    room = ctx.width - width(title) - len(clock) - 2
    line1 = title + p.fit(status, max(room, 0)) + " " + p.paint(clock, t.MUTED) + " "

    acts = [s.activity for s in sessions if s.activity]
    totals: list[Seg] = [
        ("out ", t.MUTED), (tokens(sum(a.tokens.output for a in acts)), t.TEXT),
        ("   tools ", t.MUTED), (str(sum(sum(a.tools.values()) for a in acts)), t.TEXT),
        ("   errors ", t.MUTED), (str(sum(a.errors for a in acts)), t.TEXT),
        ("   files edited ", t.MUTED), (str(sum(len(a.files) for a in acts)), t.TEXT),
    ]  # fmt: skip
    if snap.watching:
        totals.append(("   watching ", t.MUTED))
        for i, (agent, name) in enumerate(snap.watching_agents):
            colour = t.agent_colour(agent) if len(snap.watching) > 1 else t.TEXT
            totals += [(", " if i else "", t.MUTED), (name, colour)]
    else:
        totals += [("   no supported agents found on this machine", t.WARN)]
    lines = [line1, " " + p.fit(totals, ctx.width - 1)]
    for limits in snap.limits:
        lines.append(" " + p.fit(_limits_row(limits, ctx), ctx.width - 1))
    for name, problem in snap.problems.items():
        lines.append(" " + p.fit([("⚠ ", t.ERROR), (f"{name}: ", t.bold(t.ERROR)),
                                  (problem, t.TEXT)], ctx.width - 1))  # fmt: skip
    lines.append(" " * ctx.width)
    return lines


# ── frame ───────────────────────────────────────────────────────────────────
def build(snap: Snapshot, ctx: Context) -> Frame:
    sessions = sort_sessions(snap.sessions, ctx.done)
    if ctx.held:
        place = {key: i for i, key in enumerate(ctx.held)}
        sessions.sort(key=lambda s: place.get(s.key, len(place)))  # stable: new ones keep rank
    names = {s.agent_name for s in sessions} | {lim.agent_name for lim in snap.limits}
    ctx.show_agent = ctx.show_agent or len(names) > 1
    body: list[str] = []
    spans: dict[str, tuple[int, int]] = {}
    order: list[str] = []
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
    return Frame(header(snap, ctx), body, spans, order)


def render(snap: Snapshot, ctx: Context) -> str:
    frame = build(snap, ctx)
    return "\n".join(line.rstrip() for line in frame.header + frame.body)
