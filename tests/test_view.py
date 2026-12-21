from __future__ import annotations

import re
from dataclasses import replace
from datetime import UTC

import pytest

from caseback import __version__, demo
from caseback.collect import gather
from caseback.demo import DemoAgent
from caseback.gitdiff import Changes
from caseback.model import (
    Activity,
    Event,
    LimitWindow,
    Session,
    Snapshot,
    Status,
    SubAgent,
    UsageLimits,
    WaitReason,
    quiet_since,
    runs_out_at,
    window_length,
)
from caseback.ui import theme as t
from caseback.ui.text import Painter, width
from caseback.ui.view import Context, build, render

from conftest import NOW, SnapshotCheck

HOME = "/home/dev"


def context(cells: int = 100, *, color: bool = False, **kwargs: object) -> Context:
    return Context(
        now=NOW,
        width=cells,
        home=HOME,
        painter=Painter(color=color),
        tz=UTC,
        **kwargs,  # type: ignore[arg-type]
    )


def snap(sessions: list[Session], limits: UsageLimits | None = None) -> Snapshot:
    return Snapshot(
        taken_at=NOW, sessions=sessions, limits=[limits] if limits else [], watching=["Claude Code"]
    )


def demo_sessions() -> list[Session]:
    return demo.sessions(NOW, HOME, started=NOW)


def test_demo_snapshot(snapshot: SnapshotCheck) -> None:
    text = render(snap(demo_sessions(), demo.plan_limits(NOW)), context(100))
    snapshot("demo-100.txt", text.replace(__version__, "<version>") + "\n")


@pytest.mark.parametrize("cells", [60, 80, 120, 200, 240])
@pytest.mark.parametrize("color", [True, False])
def test_every_line_fills_the_terminal_exactly(cells: int, color: bool) -> None:
    sessions = demo_sessions()
    assert sessions[0].activity is not None
    sessions[0].activity.last_prompt = "修复登录错误 🚀 " * 20  # wide characters
    sessions[1].title = "标题" * 40
    ctx = context(cells, color=color, expanded={s.key for s in sessions})
    frame = build(snap(sessions, demo.plan_limits(NOW)), ctx)
    for line in frame.header + frame.body:
        assert width(line) == cells, line


def test_two_columns_on_wide_terminals() -> None:
    sessions = demo_sessions()
    frame = build(snap(sessions, None), context(200))
    first, second = frame.order[:2]
    assert frame.spans[first][0] == frame.spans[second][0]
    narrow = build(snap(sessions, None), context(120))
    assert narrow.spans[second][0] > narrow.spans[first][1]


def test_header_counts_who_needs_you_and_the_longest_wait() -> None:
    first = render(snap(demo_sessions()), context(120)).splitlines()[0]
    assert "◆ 2 need you · longest 4m10s" in first
    assert "● 2 busy" in first
    assert "done" not in first


def test_a_session_seen_to_finish_is_done_until_looked_at() -> None:
    sessions = demo.sessions(NOW + 30, HOME, started=NOW)  # the docs session has finished
    docs = next(s for s in sessions if s.title == "Write the v2 upgrade guide")
    assert docs.status is Status.IDLE
    plain = build(snap(sessions), context(120))
    marked = build(snap(sessions), context(120, done={docs.key}))

    assert "✓ DONE" not in "\n".join(plain.body)
    assert "✓ DONE Write the v2 upgrade guide" in "\n".join(marked.body)
    assert "✓ 1 done" in marked.header[0]
    assert "○ 1 idle" in marked.header[0]  # the parked session; docs isn't counted twice
    assert marked.order.index(docs.key) == 2  # straight after the two waiting sessions
    assert plain.order.index(docs.key) > 2


@pytest.mark.parametrize(
    ("reason", "words"),
    [
        (WaitReason.PERMISSION, "⏸ needs permission  "),
        (WaitReason.QUESTION, "? asks you  "),
        (WaitReason.PLAN, "⏸ plan to approve  "),
        (WaitReason.INPUT, "⏸ needs you  "),
        (None, "⏸ needs you  "),
    ],
)
def test_waiting_sessions_say_what_they_need(reason: WaitReason | None, words: str) -> None:
    s = demo_sessions()[1]
    s.waiting_for = reason
    assert s.activity is not None
    # the call isn't recorded yet: the last thing it did is shown as context
    assert words + "after Edit: src/settings.py" in render(snap([s]), context(120))
    s.activity.waiting_on = "Bash: ./deploy.sh staging"
    assert words + "Bash: ./deploy.sh staging" in render(snap([s]), context(120))
    s.activity = None  # no transcript: still says why
    assert words.rstrip() in render(snap([s]), context(120))


def test_background_agents_are_named_as_such() -> None:
    text = render(snap(demo_sessions()), context(120))
    assert "⑂ 2 agents in the background" in text
    s = demo_sessions()[3]
    assert s.activity is not None
    s.activity.agents_running, s.activity.background_agents = 3, 1
    assert "⑂ 3 agents, 1 in the background" in render(snap([s]), context(120))


def test_selection_and_details() -> None:
    sessions = demo_sessions()
    key = sessions[0].key
    text = render(snap(sessions, None), context(100, selected=key, expanded={key}))
    assert "┏━" in text
    assert "recent" in text
    assert "session c27e88b1-demo-0001" in text


def test_unknown_state_shows_what_the_agent_reported() -> None:
    [s, *_] = demo_sessions()
    s.status, s.raw_status = Status.OTHER, "shell"
    assert "? SHELL" in render(snap([s], None), context(100))


def test_empty() -> None:
    text = render(snap([], None), context(80))
    assert "no running sessions" in text
    nothing = render(Snapshot(taken_at=NOW), context(80))
    assert "no supported agents found" in nothing


def test_agents_are_named_only_when_several_are_on_screen() -> None:
    sessions = demo_sessions()
    assert " Claude Code (demo) ─" not in render(snap(sessions), context(100))
    sessions[1].agent, sessions[1].agent_name = "other", "Other Agent"
    text = render(snap(sessions, demo.plan_limits(NOW)), context(100))
    tops = [line for line in text.splitlines() if line.startswith("╭")]
    # on the card's top line, beside how long it has been in its state
    assert any("payments-api" not in line and " Other Agent ─ " in line for line in tops)
    assert sum(" Other Agent ─ " in line for line in tops) == 1
    assert sum(" Claude Code (demo) ─ " in line for line in tops) == len(sessions) - 1
    assert "◷ Claude Code (demo)" in text  # limits say whose they are


def test_each_agent_keeps_its_own_colour() -> None:
    sessions = demo_sessions()
    sessions[1].agent, sessions[1].agent_name = "antigravity", "Antigravity CLI"
    ctx = context(100)
    ctx.painter = Painter(color=True)
    text = render(snap(sessions), ctx)
    assert f"\x1b[{t.bold(t.agent_colour('antigravity'))}m Antigravity CLI " in text
    assert t.agent_colour("claude") != t.agent_colour("antigravity")
    assert t.agent_colour("someone-else") == t.agent_colour("someone-else")


def test_problems_are_shown() -> None:
    s = Snapshot(taken_at=NOW, watching=["X"], problems={"X": "couldn't read sessions: boom"})
    assert "⚠ X: couldn't read sessions: boom" in render(s, context(100))


def test_no_field_can_inject_escape_sequences() -> None:
    """Every string a source supplies is drawn without its control characters."""
    evil = "x\x1b[2J\x1b]0;owned\x07\x9b31m"
    sessions = demo_sessions()
    for i, s in enumerate(sessions):
        for name in ("session_id", "cwd", "raw_status", "name", "entrypoint", "version", "title"):
            setattr(s, name, evil)
        s.status = (Status.OTHER, Status.WAITING, Status.IDLE)[i % 3]  # IDLE ones are done
        s.waiting_for = WaitReason.QUESTION
        a = s.activity
        if a is None:
            continue
        for name in ("model", "permission_mode", "git_branch", "last_prompt", "last_action",
                     "waiting_on", "recap"):  # fmt: skip
            setattr(a, name, evil)
        a.tools[evil] += 1
        a.files = {f"{evil}/{evil}.py": NOW}
        a.recent.append(Event(NOW, "tool", evil))
    for s in sessions[1:]:
        s.agent_name = evil  # several agents on screen, so names are drawn
    limits = UsageLimits("x", evil, NOW, (LimitWindow(evil, 10.0, NOW + 60),))
    hostile = Snapshot(
        taken_at=NOW, sessions=sessions, limits=[limits], watching=[evil], problems={evil: evil}
    )
    for color in (True, False):
        ctx = context(120, color=color, expanded={s.key for s in sessions})
        ctx.done = {s.key for s in sessions}
        frame = build(hostile, ctx)
        for line in frame.header + frame.body:
            plain = re.sub(r"\x1b\[[0-9;]*m", "", line)  # our own colour codes
            assert not re.search(r"[\x00-\x1f\x7f-\x9f]", plain), repr(line)
            assert width(line) == 120


def test_a_session_with_no_tmux_pane_says_so() -> None:
    snap = gather([DemoAgent(home="/home/dev", started=NOW)], NOW)
    key = snap.sessions[0].key
    ctx = Context(now=NOW, width=100, home="/home/dev", painter=Painter(color=False))
    assert "not in tmux" not in "\n".join(build(snap, ctx).body)
    ctx.untracked = {key}
    body = build(snap, ctx)
    first, last = body.spans[key]
    assert "not in tmux" in "\n".join(body.body[first : last + 1])


@pytest.mark.parametrize("cells", [40, 50, 60, 80, 100])
def test_agent_names_fit_narrow_cards(cells: int) -> None:
    sessions = demo_sessions()
    sessions[1].agent, sessions[1].agent_name = "antigravity", "Antigravity CLI"
    frame = build(snap(sessions), context(cells))
    for line in frame.body:
        assert width(line) <= cells, line
    tops = [line.rstrip() for line in frame.body if "╮" in line]
    assert all(line.endswith("╮") for line in tops)  # every top line closes its box
    if cells >= 80:
        assert any("Antigravity CLI" in line for line in tops)


def test_narrow_60_col_header_keeps_all_usage_limits_and_counts() -> None:
    text = render(snap(demo_sessions(), demo.plan_limits(NOW)), context(60))
    lines = text.splitlines()
    assert "34%" in lines[2]
    assert "61%" in lines[2]  # both 5h and week limits remain visible
    assert "● 2" in lines[0]
    assert "○ 1" in lines[0]  # compact status counts don't clip off


def test_compact_cards_and_no_animation() -> None:
    sessions = demo_sessions()
    frame = build(snap(sessions), context(80, compact=True, animate=False))
    # Each compact card is 3 lines tall -> 6 * 3 = 18 body lines
    assert len(frame.body) == len(sessions) * 3
    body_text = "\n".join(frame.body)
    assert "● BUSY" in body_text  # static glyph when animate=False
    # Expanding a card in compact mode shows full details for that card
    expanded = build(snap(sessions), context(80, compact=True, expanded={sessions[0].key}))
    assert len(expanded.body) > len(frame.body)


def test_unknown_context_window_is_guessed_and_cacheless_tokens() -> None:
    s = demo_sessions()[0]
    assert s.activity is not None
    s.activity.context_window = 0  # neither Claude Code nor agy reports one
    s.activity.tokens.cache_write = 0
    text = render(snap([s]), context(100))
    assert "61k/200k" in text
    assert "0 write" not in text
    s.activity.model_id = "gemini-4-neon-high"
    assert "61k/1.0M" in render(snap([s]), context(100))
    s.activity.context_window = 128_000  # an adapter that knows it
    assert "61k/128k" in render(snap([s]), context(100))

    # Input-only tokens still display
    s.activity.tokens.output = 0
    s.activity.tokens.cache_read = 0
    s.activity.tokens.input = 4_200
    text2 = render(snap([s]), context(100))
    assert "Σ in 4k" in text2


def test_two_columns_start_at_160_cols() -> None:
    sessions = demo_sessions()
    frame = build(snap(sessions), context(160))
    first, second = frame.order[:2]
    assert frame.spans[first][0] == frame.spans[second][0]


def test_multi_agent_usage_limit_rows_align_in_columns() -> None:
    limits = [
        UsageLimits(
            "antigravity",
            "Antigravity CLI",
            NOW,
            (
                LimitWindow("5h", 39.0, NOW + 3 * 3600 + 26 * 60),
                LimitWindow("week", 9.0, NOW + 6 * 86400 + 22 * 3600),
            ),
        ),
        UsageLimits(
            "claude",
            "Claude Code",
            NOW,
            (
                LimitWindow("5h", 8.0, NOW + 4 * 3600 + 21 * 60),
                LimitWindow("week", 25.0, NOW + 5 * 86400 + 9 * 3600),
            ),
        ),
    ]
    s = Snapshot(
        taken_at=NOW,
        sessions=[],
        limits=limits,
        watching=["Antigravity CLI", "Claude Code"],
        agent_ids=["antigravity", "claude"],
    )
    lines = [line for line in render(s, context(120)).splitlines() if "◷" in line]
    assert len(lines) == 2
    # Both `5h` and `week` columns start at the exact same horizontal offset across agents
    assert lines[0].index("5h") == lines[1].index("5h")
    assert lines[0].index("%") == lines[1].index("%")
    assert lines[0].index("week") == lines[1].index("week")


def test_token_line_uses_unambiguous_label_value_ordering() -> None:
    s = demo_sessions()[0]
    assert s.activity is not None
    text = render(snap([s]), context(100))
    assert "cache: read 2.1M, write 150k" in text
    assert "turns 1  avg 52s  last 52s" in text
    s.activity.tokens.cache_write = 0
    text_no_write = render(snap([s]), context(100))
    assert "cache: read 2.1M  " in text_no_write
    assert "write" not in text_no_write


def test_old_limits_say_so_at_every_width() -> None:
    old = UsageLimits(
        "claude", "Claude Code", NOW - 3 * 3600,
        (LimitWindow("5h", 40.0, NOW + 3600), LimitWindow("week", 20.0, NOW + 86400)),
    )  # fmt: skip
    for cells in (60, 80, 100, 140):
        header = "\n".join(render(snap(demo_sessions(), old), context(cells)).splitlines()[:4])
        assert "3h00m" in header, cells
    fresh = replace(old, captured_at=NOW - 60)
    assert " ago" not in render(snap(demo_sessions(), fresh), context(140)).splitlines()[2]


def test_old_agy_limits_with_four_windows_say_so_in_narrow_panes() -> None:
    claude = UsageLimits(
        "claude", "Claude Code", NOW - 60,
        (LimitWindow("5h", 40.0, NOW + 3600), LimitWindow("week", 20.0, NOW + 86400)),
    )  # fmt: skip
    agy = UsageLimits(
        "antigravity", "Antigravity CLI", NOW - 3 * 3600,
        tuple(LimitWindow(f"{group} {w}", 30.0, NOW + 3600)
              for group in ("gemini", "claude/gpt") for w in ("5h", "week")),
    )  # fmt: skip
    shot = Snapshot(
        taken_at=NOW, sessions=demo_sessions(), limits=[claude, agy],
        watching=["Claude Code", "Antigravity CLI"], agent_ids=["claude", "antigravity"],
    )  # fmt: skip
    for cells in (60, 70, 80, 100, 120):
        lines = render(shot, context(cells)).splitlines()[:5]
        [row] = [line for line in lines if "Antigravity CLI" in line and "gemini" in line]
        assert "3h00m" in row, (cells, row)
        assert width(row) <= cells
        assert "claude/gpt week" in row or "…" in row  # a window left out says so


def test_window_lengths_come_from_their_labels() -> None:
    assert window_length("5h") == 5 * 3600
    assert window_length("week") == 7 * 86400
    assert window_length("gemini 5h") == 5 * 3600
    assert window_length("2w") == 14 * 86400
    assert window_length("90m") == 90 * 60
    assert window_length("?") == window_length("monthly") == 0


def test_a_limit_used_faster_than_its_window_goes_says_when_it_runs_out() -> None:
    week = 7 * 86400
    started = NOW - 2 * 86400
    ahead = LimitWindow("week", 50.0, started + week)  # half used, 2 of 7 days gone
    assert runs_out_at(ahead, NOW, NOW) == started + 4 * 86400
    early_days = LimitWindow("week", 40.0, started + week)  # ahead, but under half used
    assert runs_out_at(early_days, NOW, NOW) == 0
    on_pace = LimitWindow("week", 25.0, started + week)
    assert runs_out_at(on_pace, NOW, NOW) == 0  # lasts the week
    just = LimitWindow("week", 30.0, started + week)  # out 6h40m short: too close to say
    assert runs_out_at(just, NOW, NOW) == 0
    early = LimitWindow("5h", 20.0, NOW + 4.8 * 3600)  # 12 minutes in: too soon to say
    assert runs_out_at(early, NOW, NOW) == 0
    assert runs_out_at(LimitWindow("?", 90.0, NOW + 60), NOW, NOW) == 0
    assert runs_out_at(LimitWindow("week", 100.0, started + week), NOW, NOW) == 0


def _busy(last_written: float, **activity: object) -> Session:
    a = Activity(last_written=last_written, last_action="Bash: make test", **activity)  # type: ignore[arg-type]
    return Session("demo", "Demo", "s1", 1, "/w", Status.BUSY, "busy", True, NOW - 3600,
                   NOW - 900, activity=a)  # fmt: skip


def test_a_busy_session_that_has_written_nothing_for_a_while_is_quiet() -> None:
    assert quiet_since(_busy(NOW - 400), NOW) == NOW - 400
    assert quiet_since(_busy(NOW - 60), NOW) == 0  # not long enough
    assert quiet_since(_busy(NOW - 400, waiting_on="Bash: make test"), NOW) == 0  # a tool runs
    idle = replace(_busy(NOW - 400), status=Status.IDLE)
    assert quiet_since(idle, NOW) == 0
    # its sub-agents' writing counts; one caseback can't see might be working
    working = SubAgent(last_active=NOW - 30)
    assert quiet_since(_busy(NOW - 400, agents_running=1, subagents=[working]), NOW) == 0
    assert quiet_since(_busy(NOW - 400, agents_running=2, subagents=[]), NOW) == 0
    stalled = SubAgent(last_active=NOW - 350)
    assert quiet_since(_busy(NOW - 400, agents_running=1, subagents=[stalled]), NOW) == NOW - 350


def test_a_quiet_session_says_so_on_its_card() -> None:
    snap = Snapshot(NOW, sessions=[_busy(NOW - 7 * 60)])
    text = render(snap, Context(now=NOW, width=100, home="/w", painter=Painter(color=False)))
    assert "… quiet 7m00s  nothing written since: thinking, waiting on its API, or stuck" in text


CTX100 = Context(now=NOW, width=100, home="/w", painter=Painter(color=False))


def test_a_busy_session_failing_the_same_call_again_and_again_says_so() -> None:
    s = _busy(NOW - 10)
    assert s.activity is not None
    for at in (NOW - 400, NOW - 200, NOW - 20):
        s.activity.failed(at, "Bash: make test")
    text = render(Snapshot(NOW, sessions=[s]), CTX100)
    assert "✗ failed 3× in 10m  Bash: make test" in text
    idle = replace(s, status=Status.IDLE)
    text = render(Snapshot(NOW, sessions=[idle]), CTX100)
    assert "failed 3×" not in text  # over: it stopped


def test_cards_count_down_a_warm_prompt_cache_and_count_compactions() -> None:
    s = replace(_busy(NOW - 10), status=Status.IDLE)
    assert s.activity is not None
    s.activity.cache_expires_at = NOW + 42 * 60
    s.activity.compactions = 2
    s.activity.context_tokens = s.activity.peak_context_tokens = 74_000
    text = render(Snapshot(NOW, sessions=[s]), CTX100)
    assert "cache warm 42m00s" in text
    assert "⇣2" in text
    s.activity.cache_expires_at = NOW - 1
    assert "cache warm" not in render(Snapshot(NOW, sessions=[s]), CTX100)


def test_details_say_what_is_uncommitted_and_each_edited_files_lines() -> None:
    s = replace(_busy(NOW - 10), status=Status.IDLE, cwd="/w/app")
    assert s.activity is not None
    s.activity.files = {"/w/app/old.py": NOW - 90, "/w/app/b.py": NOW - 60, "/w/app/a.py": NOW - 30}
    changes = Changes({"a.py": (12, 3), "c.py": (1, 1)}, ("b.py",))
    ctx = replace(CTX100, expanded={s.key}, changes={"/w/app": changes})
    text = render(Snapshot(NOW, sessions=[s]), ctx)
    assert "uncommitted  2 files  +13 −4  ·  1 new" in text
    assert "✎ a.py  +12 −3" in text
    assert "✎ b.py  new" in text
    assert re.search(r"✎ old\.py +│", text)  # not in the diff: nothing said about it
    clean = replace(ctx, changes={"/w/app": Changes()})
    assert "nothing uncommitted" in render(Snapshot(NOW, sessions=[s]), clean)


def test_linked_cross_provider_sessions_show_parent_and_child_indicators() -> None:
    parent = Session(
        "claude", "Claude Code", "p1", 10, "/w/app", Status.IDLE, "idle", True, NOW - 600, NOW - 60,
        title="Refactor auth", activity=Activity(last_action="said: done"),
    )  # fmt: skip
    child = Session(
        "codex", "Codex CLI", "c1", 11, "/w/app", Status.BUSY, "busy", True, NOW - 30, NOW - 30,
        title="Check auth diff", activity=Activity(last_action="Read: auth.py"),
    )  # fmt: skip
    ctx = replace(CTX100, links={child.key: (parent.key, "review")})
    text = render(Snapshot(NOW, sessions=[parent, child]), ctx)
    assert "⑂ review  Codex CLI  busy  Check auth diff" in text
    assert "← review for Refactor auth" in text


@pytest.mark.parametrize("bad", [1.7e12, float("inf"), float("nan"), -62135600400.0])
def test_a_time_no_clock_can_show_doesnt_stop_the_view(bad: float) -> None:
    # a reset time in milliseconds, or a year-1 timestamp, from an agent's file
    limits = UsageLimits("x", "X", NOW, (LimitWindow("5h", 90.0, bad),))
    text = render(snap([], limits), context())
    assert "5h" in text
    assert context().clock(bad, "%H:%M") == "--:--"


def test_a_read_only_session_says_so_once() -> None:
    sandboxed = replace(demo_sessions()[1], read_only=True)  # Codex's read-only sandbox, say
    assert "read-only" in render(snap([sandboxed]), context())
    planning = replace(demo_sessions()[0], read_only=True)
    assert planning.activity is not None
    planning.activity.permission_mode = "plan"
    text = render(snap([planning]), context())
    assert " plan " in text
    assert "read-only" not in text


def test_overlap_warning_survives_filter_and_expands() -> None:
    from caseback.export import snapshot_dict

    first, second = demo_sessions()[:2]
    first.cwd, second.cwd = "/repo", "/repo/src"
    first.activity = Activity(files={"src/a.py": NOW, "/repo/b.py": NOW})
    second.activity = Activity(files={"./a.py": NOW - 600, "../b.py": NOW})
    second.title = "Fix parser"
    full = snap([first, second])
    keys = sorted([first.key, second.key])
    assert snapshot_dict(full)["edit_overlaps"] == {"/repo/src/a.py": keys, "/repo/b.py": keys}
    filtered = build(snap([first]), context(compact=True), unfiltered=full)
    assert "overlapping edits src/a.py +1 with Fix parser" in "\n".join(filtered.body)
    expanded = render(full, context(expanded={first.key}))
    assert "overlapping edits /repo/b.py with Fix parser" in expanded
    assert expanded.count("overlapping edits") == 3


def test_overlaps_ignore_old_edits_exits_and_separate_worktrees() -> None:
    first, second = demo_sessions()[:2]
    first.cwd, second.cwd = "/repo", "/other"
    first.activity = Activity(files={"a": NOW, "./a": NOW, "b": NOW})
    second.activity = Activity(files={"a": NOW, "/repo/b": NOW - 601})
    assert not snap([first, second]).edit_overlaps()
    second.cwd, second.alive = "/repo", False
    assert not snap([first, second]).edit_overlaps()


def test_provider_plans_align_and_give_way_to_usage_on_narrow_screens() -> None:
    snapshot = gather(demo.demo_agents(home=HOME, started=NOW), NOW)
    rows = [row for row in render(snapshot, context(150)).splitlines() if "◷" in row]
    assert [row.split("5h")[0].strip().split("(demo)")[-1].strip() for row in rows] == [
        "Team",
        "Plus",
        "AI Pro",
    ]
    assert len({row.index("5h") for row in rows}) == 1
    snapshot.limits = [
        replace(lim, plan="A very long subscription name") for lim in snapshot.limits
    ]
    narrow = render(snapshot, context(68))
    assert "subscription" not in narrow
    assert all("week" in row for row in narrow.splitlines() if "◷" in row)


def test_team_header_shows_slots_done_and_ignores_collected_plan_wait() -> None:
    from caseback.model import WaitReason
    from caseback.ui.view import TeamGroup

    lead = Session(
        "antigravity", "Antigravity CLI", "l1", 10, "/repo", Status.IDLE, "idle", True, NOW, NOW
    )
    mate = Session(
        "claude",
        "Claude Code",
        "c1",
        11,
        "/repo",
        Status.WAITING,
        "waiting",
        True,
        NOW,
        NOW,
        waiting_for=WaitReason.PLAN,
    )
    tid = "a" * 32
    ctx = context(
        140,
        session_teams={lead.key: tid, mate.key: tid},
        team_groups={
            tid: TeamGroup(
                team_id=tid,
                label="caseback",
                lead_key=lead.key,
                slots_used=2,
                max_agents=4,
                done_occupying=1,
                done_keys=frozenset({mate.key}),
            )
        },
    )
    rendered = render(snap([lead, mate]), ctx)
    assert "2/4 slots" in rendered
    assert "1 done" in rendered
    assert "active teammate" not in rendered
