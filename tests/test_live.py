from __future__ import annotations

import json
import os
import shlex
import shutil
import signal
import subprocess
import threading
import time
from collections.abc import Collection, Sequence
from dataclasses import replace
from pathlib import Path

import pytest

from caseback import demo
from caseback.agents import process
from caseback.agents.claude.agent import ClaudeCode
from caseback.collect import gather
from caseback.demo import DemoAgent
from caseback.launch import Choice, Launcher
from caseback.model import LimitWindow, Session, Snapshot, Status, UsageLimits, WaitReason
from caseback.ui import live
from caseback.ui import tmux as tmux_module
from caseback.ui.live import LiveView, Picker, _cut_short, read_keys
from caseback.ui.text import Painter, width
from caseback.ui.tmux import Pane, Start, Tmux
from caseback.ui.view import Context, Frame, build
from test_tmux import FakeServer

from conftest import NOW, Run, children, pane_format, wait_for


def make_view(bell: bool = False) -> LiveView:
    agent = DemoAgent(home="/home/dev", started=NOW)
    return LiveView(
        lambda now: gather([agent], now), Painter(color=False),
        interval=2, bell=bell, context_window=0,
    )  # fmt: skip


def press(view: LiveView, key: str) -> bool:
    """One key press, on a frame built from what the view holds now."""
    frame = build(view.snapshot, Context(now=NOW, width=100, home="/w", painter=view.painter))
    return view.handle(key, frame, 10)


@pytest.fixture
def terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        shutil, "get_terminal_size", lambda fallback=(0, 0): os.terminal_size((100, 30))
    )


def test_keys_from_raw_input() -> None:
    r, w = os.pipe()
    os.write(w, b"jk\x1b[A\x1b[B\x1b[C\x1b[D\x1b[5~\x1b[6~\x1b[H\x1bOA\x1bOB\x1bOFq")
    assert read_keys(r) == [
        "j",
        "k",
        "up",
        "down",
        "right",
        "left",
        "pgup",
        "pgdn",
        "home",
        "up",
        "down",
        "end",
        "q",
    ]
    os.close(r)
    os.close(w)


def test_navigation_expand_and_quit(terminal: None, capsys: pytest.CaptureFixture[str]) -> None:
    view = make_view()
    view.refresh(NOW)
    frame, page = view.draw(0)
    keys = frame.order
    assert view.selected == keys[0]

    assert view.handle("j", frame, page)
    assert view.selected == keys[1]
    assert view.handle("G", frame, page)
    assert view.selected == keys[-1]
    assert view.handle("k", frame, page)
    assert view.selected == keys[-2]
    assert view.handle("g", frame, page)
    assert (view.selected, view.scroll) == (keys[0], 0)

    assert view.handle("\r", frame, page)
    assert view.expanded == {keys[0]}
    assert view.handle("\x1b", frame, page)
    assert view.expanded == set()

    assert view.handle("pgdn", frame, page)
    assert view.scroll >= page
    assert view.selected != keys[0]
    frame, page = view.draw(1)  # draw must not snap scroll back to the top
    assert view.scroll >= page
    scrolled = view.scroll
    assert view.handle("pgup", frame, page)
    assert view.scroll < scrolled
    frame, page = view.draw(2)
    assert view.scroll == 0

    assert not view.handle("q", frame, page)
    assert "caseback" in capsys.readouterr().out


def test_scrolls_to_keep_the_selection_on_screen(
    terminal: None, capsys: pytest.CaptureFixture[str]
) -> None:
    view = make_view()
    view.refresh(NOW)
    frame, page = view.draw(0)
    view.handle("G", frame, page)
    frame, _ = view.draw(1)
    first, _ = frame.spans[frame.order[-1]]
    assert view.scroll <= first
    assert "/" in capsys.readouterr().out  # the "11-36/49" position marker


def test_open_folder_reports_failure(terminal: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(live, "open_folder", lambda path: False)
    view = make_view()
    view.refresh(NOW)
    frame, page = view.draw(0)
    view.handle("o", frame, page)
    assert "can't open" in view.flash


def test_bell_rings_when_a_busy_session_stops(
    terminal: None, capsys: pytest.CaptureFixture[str]
) -> None:
    view = make_view(bell=True)
    view.refresh(NOW)
    view._last_status = {s.key: s.status for s in view.sessions}
    busy = next(k for k, st in view._last_status.items() if st.value == "busy")
    view.load = lambda now: Snapshot(
        taken_at=now,
        sessions=[s for s in demo.sessions(now, "/home/dev", started=NOW) if s.key != busy]
        + [_idle(busy)],
    )
    view.refresh(NOW)
    assert "\a" in capsys.readouterr().out


@pytest.mark.parametrize("enabled", [True, False])
def test_reset_bell_needs_a_fresh_report_for_the_exhausted_window(
    capsys: pytest.CaptureFixture[str], enabled: bool
) -> None:
    view = make_view(bell=enabled)

    def report(agent: str, captured: float, used: float, reset: float) -> None:
        limit = UsageLimits(agent, agent, captured, (LimitWindow("5h", used, reset),))
        view._apply_snapshot(Snapshot(NOW + 60, limits=[limit]))

    report("alpha", NOW - 1, 100, NOW)
    report("beta", NOW + 1, 10, NOW + 500)
    report("alpha", NOW - 1, 100, NOW)
    assert "\a" not in capsys.readouterr().out
    report("alpha", NOW + 2, 5, NOW + 500)
    assert capsys.readouterr().out.count("\a") == int(enabled)
    if enabled:
        assert view.flash == "alpha 5h limit reset"
    report("alpha", NOW - 1, 100, NOW)
    report("alpha", NOW + 3, 8, NOW + 500)
    assert "\a" not in capsys.readouterr().out


def _idle(key: str) -> Session:
    s = next(s for s in demo.sessions(NOW, "/home/dev", started=NOW) if s.key == key)
    s.status = Status.IDLE
    return s


def test_open_folder_refuses_missing_paths(tmp_path: Path) -> None:
    assert not live.open_folder(str(tmp_path / "missing"))


# ── done: finished while watched, not looked at since ───────────────────────
DOCS = "demo:e4a6f019-demo-0003"  # busy at first, finishes DOCS_FINISH_AFTER seconds in


def finished_view() -> LiveView:
    view = make_view()
    view.refresh(NOW)
    view.refresh(NOW + demo.DOCS_FINISH_AFTER + 1)
    return view


def test_a_session_that_finishes_is_done(
    terminal: None, capsys: pytest.CaptureFixture[str]
) -> None:
    view = finished_view()
    assert view.done == {DOCS}
    frame, _ = view.draw(0)
    assert frame.order.index(DOCS) == 2  # after the two waiting sessions
    assert "✓ 1 done" in capsys.readouterr().out


def test_nothing_is_done_on_the_first_look() -> None:
    view = make_view()
    view.refresh(NOW + demo.DOCS_FINISH_AFTER + 1)  # finished before caseback started
    assert view.done == set()


def test_idle_straight_after_waiting_is_not_done() -> None:
    """You were there to answer it, so you have seen it."""
    view = make_view()
    view.refresh(NOW)
    waiting = demo.sessions(NOW, "/home/dev", started=NOW)[1]
    view.load = lambda now: Snapshot(now, sessions=[_with_status(waiting, Status.WAITING)])
    view.refresh(NOW)
    view.load = lambda now: Snapshot(now, sessions=[_with_status(waiting, Status.IDLE)])
    view.refresh(NOW + 5)
    assert view.done == set()


def test_selecting_a_done_session_marks_it_seen(
    terminal: None, capsys: pytest.CaptureFixture[str]
) -> None:
    view = finished_view()
    frame, page = view.draw(0)
    assert view.selected != DOCS  # drawing picks a selection, but that isn't looking
    assert view.done == {DOCS}
    view.handle("j", frame, page)
    view.handle("j", frame, page)
    assert view.selected == DOCS
    assert view.done == set()


def test_a_done_session_already_selected_stays_done_until_a_key(
    terminal: None, capsys: pytest.CaptureFixture[str]
) -> None:
    view = make_view()
    view.refresh(NOW)
    view.selected = DOCS
    view.refresh(NOW + demo.DOCS_FINISH_AFTER + 1)
    frame, page = view.draw(0)
    assert view.done == {DOCS}  # selected while you were away: not seen yet
    view.handle("\r", frame, page)  # opening it is looking at it
    assert view.done == set()


def test_x_clears_every_done_session(terminal: None, capsys: pytest.CaptureFixture[str]) -> None:
    view = finished_view()
    frame, page = view.draw(0)
    view.handle("x", frame, page)
    assert view.done == set()
    assert view.flash == "cleared 1 done"
    view.handle("x", frame, page)
    assert view.flash == "nothing marked done"


def test_a_done_session_that_starts_working_again_is_no_longer_done() -> None:
    view = finished_view()
    busy = [_with_status(s, Status.BUSY) if s.key == DOCS else s for s in view.sessions]
    view.load = lambda now: Snapshot(now, sessions=busy)
    view.refresh(NOW + 20)
    assert view.done == set()


def test_done_marks_are_kept_for_the_next_run(tmp_path: Path) -> None:
    marks = tmp_path / "live" / "done.json"
    view = finished_view()
    view.marks = marks
    view.save_marks()
    assert json.loads(marks.read_text()) == {"done": [DOCS]}

    again = make_view()  # caseback started again
    again.marks, again.done = marks, live.load_marks(marks)
    again.refresh(NOW + demo.DOCS_FINISH_AFTER + 5)
    assert again.done == {DOCS}  # still idle, still unseen
    busy = [_with_status(s, Status.BUSY) if s.key == DOCS else s for s in again.sessions]
    again.load = lambda now: Snapshot(now, sessions=busy)
    again.refresh(NOW + demo.DOCS_FINISH_AFTER + 10)
    assert again.done == set()  # working again: no longer done, nor kept
    assert json.loads(marks.read_text()) == {"done": []}

    # clearing or looking at a done mark saves straight away, before the next poll
    again = finished_view()
    again.marks = marks
    again.save_marks()
    again.look_at(DOCS)
    assert json.loads(marks.read_text()) == {"done": []}

    again = finished_view()
    again.marks = marks
    again.save_marks()
    press(again, "x")
    assert json.loads(marks.read_text()) == {"done": []}

    # an -a filtered dashboard keeps its own marks working while preserving other agents'
    marks.write_text(json.dumps({"done": [DOCS, "codex:other-session"]}))
    scoped = live.LiveView(
        lambda now: Snapshot(now, sessions=demo.sessions(now, "/home/dev", started=NOW)),
        Painter(color=False),
        interval=2,
        bell=False,
        context_window=0,
        marks=marks,
        only_agents={"demo"},
    )
    assert scoped.done == {DOCS}
    scoped.refresh(NOW + demo.DOCS_FINISH_AFTER + 5)
    assert scoped.done == {DOCS}
    scoped.look_at(DOCS)
    assert json.loads(marks.read_text()) == {"done": ["codex:other-session"]}


def test_kept_marks_that_make_no_sense_are_dropped(tmp_path: Path) -> None:
    marks = tmp_path / "done.json"
    for text in ("not json", "[1]", '{"done": "x"}', '{"done": [1, null, "' + "x" * 300 + '"]}'):
        marks.write_text(text)
        assert live.load_marks(marks) == set()
    assert live.load_marks(tmp_path / "missing.json") == set()
    assert live.load_marks(None) == set()


def test_tab_goes_round_the_sessions_that_need_you(
    terminal: None, capsys: pytest.CaptureFixture[str]
) -> None:
    view = finished_view()  # two waiting, then DOCS done
    frame, page = view.draw(0)
    status = {s.key: s.status for s in view.sessions}
    needing = [k for k in frame.order if status[k] is Status.WAITING or k == DOCS]
    assert len(needing) == 3
    seen = []
    for _ in range(4):
        view.handle("\t", frame, page)
        seen.append(view.selected)
    assert seen == [*needing[1:], needing[0], needing[1]]  # from the top one, going round
    assert view.done == set()  # going to the done one was looking at it


def test_while_you_were_away_says_what_happened(
    terminal: None, capsys: pytest.CaptureFixture[str]
) -> None:
    view = make_view()
    view.refresh(NOW)
    view.handle("blur", *view.draw(0))  # off to another window
    view.refresh(NOW + demo.DOCS_FINISH_AFTER + 1)
    view.handle("focus", *view.draw(1))
    assert view.flash.startswith("while you were away: ")
    assert "finished" in view.flash
    view.flash = ""
    view.handle("focus", *view.draw(2))
    assert view.flash == ""  # said once


def test_nothing_is_saved_up_while_you_watch() -> None:
    view = make_view()
    view.refresh(NOW)
    view.refresh(NOW + demo.DOCS_FINISH_AFTER + 1)  # finished in front of you
    assert view.news == {}


def test_the_footer_never_wraps(terminal: None) -> None:
    view = make_view()
    for cols in (20, 60, 100):
        assert width(view.footer(cols, total=80, view=30)) <= cols - 1
        assert width(view.footer(cols, total=10, view=30)) <= cols - 1


def _with_status(s: Session, status: Status) -> Session:
    from dataclasses import replace

    return replace(s, status=status)


# ── jumping into tmux panes ─────────────────────────────────────────────────
LEDGER = "demo:c27e88b1-demo-0001"  # waiting, top of the list


class FakeTmux(Tmux):
    """A Tmux whose sessions sit in panes by fiat, recording what it is asked to do."""

    def __init__(self, panes: dict[str, str], on_screen: Collection[str] = ()) -> None:
        super().__init__(run=self.answer, ttys=lambda pids: {}, tty="/dev/ttys050")
        self.places, self.visible = panes, set(on_screen)
        self.calls: list[list[str]] = []

    def answer(self, args: list[str]) -> str | None:
        self.calls.append(args)
        if args[0] == "list-keys":
            return None  # Ctrl-\\ isn't bound
        if "-P" in args:  # a new pane
            made = {"#{pane_id}": "%9", "#{session_id}": "$0", "#{window_id}": "@9"}
            return "\t".join(made[f] for f in args[args.index("-F") + 1].split("\t")) + "\n"
        return "1 2\n" if args[0] == "display-message" and "-p" in args else ""

    def refresh(self, sessions: object) -> None:
        self.running = True
        self.panes = {k: Pane(p, "$0", "@1", "/dev/x") for k, p in self.places.items()}
        self.layout = {p.id: p for p in self.panes.values()}
        self.viewed = {k for k, p in self.places.items() if p in self.visible}

    def told(self) -> list[str]:
        return [c[-1] for c in self.calls if c[:2] == ["display-message", "-l"]]


def where(view: LiveView) -> tuple[str | None, str | None]:
    """Where the view is, read through a call so type narrowing doesn't hide changes."""
    return view.away, view.selected


def tmux_view(tmux: FakeTmux) -> LiveView:
    view = make_view()
    view.tmux = tmux
    return view


def test_focus_events_are_keys() -> None:
    r, w = os.pipe()
    os.write(w, b"\x1b[I\x1b[O")
    assert read_keys(r) == ["focus", "blur"]
    os.close(r)
    os.close(w)


def test_enter_jumps_to_a_session_in_tmux(
    terminal: None, capsys: pytest.CaptureFixture[str]
) -> None:
    view = tmux_view(FakeTmux({LEDGER: "%1"}))
    view.refresh(NOW)
    frame, page = view.draw(0)
    assert "⏎ jump in" in capsys.readouterr().out
    assert view.selected == LEDGER
    view.handle("\r", frame, page)
    assert (view.jump_to, view.expanded) == (LEDGER, set())
    view.handle(" ", frame, page)  # space still opens the details
    assert view.expanded == {LEDGER}


def test_enter_shows_details_for_a_session_outside_tmux(
    terminal: None, capsys: pytest.CaptureFixture[str]
) -> None:
    view = tmux_view(FakeTmux({DOCS: "%1"}))
    view.refresh(NOW)
    frame, page = view.draw(0)
    view.handle("\r", frame, page)  # the ledger session has no pane
    assert view.jump_to is None
    assert view.expanded == {LEDGER}
    assert "isn't in a tmux pane" in view.flash


def test_a_session_on_screen_in_tmux_is_never_done() -> None:
    view = tmux_view(FakeTmux({DOCS: "%1"}, on_screen={"%1"}))
    view.refresh(NOW)
    view.refresh(NOW + demo.DOCS_FINISH_AFTER + 1)
    assert view.done == set()


def test_while_away_caseback_says_who_needs_you() -> None:
    tmux = FakeTmux({LEDGER: "%1"})
    view = tmux_view(tmux)
    view.refresh(NOW)
    view.away, view.back_key = "/dev/ttys050", "Ctrl-b d"
    view.refresh(NOW + demo.DOCS_FINISH_AFTER + 1)
    assert tmux.told() == ["caseback  ✓ Write the v2 upgrade guide: done  (Ctrl-b d to go back)"]
    view.away = None
    view.refresh(NOW + 30)
    assert len(tmux.told()) == 1  # only while you're away


def test_coming_back_starts_at_whoever_needs_you_most(
    terminal: None, capsys: pytest.CaptureFixture[str]
) -> None:
    view = tmux_view(FakeTmux({LEDGER: "%1"}))
    view.refresh(NOW)
    frame, page = view.draw(0)
    view.handle("j", frame, page)
    view.handle("focus", frame, page)  # not away: nothing happens
    assert view.selected != LEDGER
    view.away = "/dev/ttys080"
    view.handle("focus", frame, page)
    assert where(view) == (None, None)
    view.draw(0)
    assert view.selected == LEDGER


class FakeProcess:
    def __init__(self, args: list[str], env: dict[str, str]) -> None:
        self.args, self.env, self.waits = args, env, 0

    def wait(self, timeout: float) -> int:
        self.waits += 1
        if self.waits == 1:
            raise subprocess.TimeoutExpired(self.args, timeout)
        return 0

    def poll(self) -> int:
        return 0


def test_a_jump_from_outside_tmux_attaches_and_comes_back(
    terminal: None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    started: list[FakeProcess] = []

    def popen(args: list[str], env: dict[str, str]) -> FakeProcess:
        started.append(FakeProcess(args, env))
        return started[-1]

    monkeypatch.setattr(subprocess, "Popen", popen)
    monkeypatch.setenv("TMUX", "/tmp/elsewhere,1,0")
    tmux = FakeTmux({LEDGER: "%1"})
    view = tmux_view(tmux)
    view.refresh(NOW)
    view.jump_to = LEDGER
    view.jump(fd=0, saved=None)

    [proc] = started
    assert proc.args == ["tmux", "attach-session", "-t", "$0"]
    assert "TMUX" not in proc.env  # attach from outside, never nested
    assert ["select-window", "-t", "%1"] in tmux.calls
    assert tmux.told() == ["caseback: Ctrl-\\ or Ctrl-b d comes back here"]
    assert any(c[0] == "bind-key" and c[-2] == "detach-client" for c in tmux.calls)
    out = capsys.readouterr().out
    assert out.index(live.SCREEN_OFF) < out.index(live.SCREEN_ON)  # handed over, then back
    assert where(view) == (None, LEDGER)  # back, with the session you were in selected
    assert view.jump_to is None


def test_a_jump_from_inside_tmux_puts_the_session_beside_caseback() -> None:
    tmux = FakeTmux({LEDGER: "%1"})
    view = tmux_view(tmux)
    view.refresh(NOW)
    tmux.own = Pane("%7", "$0", "@2", "/dev/ttys050")
    tmux.layout["%7"] = tmux.own
    tmux.clients, tmux.home = {"/dev/ttys090": "%7"}, "/dev/ttys090"
    view.jump_to = LEDGER
    view.jump(fd=0, saved=None)
    assert ["join-pane", "-h", "-l", "50%", "-s", "%1", "-t", "%7"] in tmux.calls
    assert any(c[0] == "bind-key" and "/dev/ttys090" in c[6] for c in tmux.calls)
    assert (view.away, view.back_key) == ("/dev/ttys090", "Ctrl-\\ or a click on caseback")
    # no tmux message: while one shows, tmux stops drawing your panes. caseback says it
    assert tmux.told() == []
    assert "Ctrl-\\ or a click on caseback comes back" in view.footer(120, 0, 10)


def test_no_messages_while_caseback_is_on_screen_beside_the_session() -> None:
    tmux = FakeTmux({LEDGER: "%1"})
    view = tmux_view(tmux)
    view.refresh(NOW)
    tmux.own = Pane("%7", "$0", "@1", "/dev/ttys050")  # same window as the session
    tmux.layout["%7"] = tmux.own
    tmux.clients, tmux.home = {"/dev/ttys090": "%1"}, "/dev/ttys090"
    view.away = "/dev/ttys090"
    view.tell_away({DOCS})
    assert tmux.told() == []


# ── starting sessions ───────────────────────────────────────────────────────
NEW = [
    Choice("~/alpha", "X", "/w/alpha", ("sh",), ("CLAUDE_CONFIG_DIR",)),
    Choice("~/beta", "X", "/w/beta", ("sh",)),
]


class FakeLauncher(Launcher):
    def __init__(self) -> None:
        super().__init__([], home="/w", here="/w")
        self.running: set[str] = set()

    def new(self) -> list[Choice]:
        return list(NEW)

    def resume(self, running: Collection[str]) -> list[Choice]:
        self.running = set(running)
        return []


def where_started(view: LiveView) -> tuple[object, object]:
    return view.picker, view.start_with


def launch_view(tmux: FakeTmux | None = None) -> LiveView:
    view = tmux_view(tmux or FakeTmux({}))
    view.launcher = FakeLauncher()
    view.refresh(NOW)
    return view


def test_without_tmux_there_is_nothing_to_start_in() -> None:
    view = make_view()
    view.refresh(NOW)
    press(view, "n")
    assert view.picker is None
    assert view.flash == "starting a session needs tmux"


def test_n_opens_a_picker_that_takes_every_key_until_you_choose(terminal: None) -> None:
    view = launch_view()
    press(view, "n")
    assert view.picker is not None
    for key in ["q", "x", "\x7f", "\x7f", "b", "e"]:  # typed, not obeyed
        assert press(view, key)
    assert view.picker.typed == "be"
    assert [c.label for c in view.picker.shown] == ["~/beta"]
    press(view, "\r")
    assert where_started(view) == (None, NEW[1])


def test_escape_closes_the_picker_and_down_moves_in_it() -> None:
    view = launch_view()
    press(view, "n")
    press(view, "down")
    press(view, "down")
    assert view.picker is not None
    assert view.picker.index == 1
    press(view, "\x1b")
    assert view.picker is None
    assert view.start_with is None


def test_resume_leaves_out_what_is_running_and_says_when_there_is_nothing() -> None:
    view = launch_view()
    press(view, "r")
    assert isinstance(view.launcher, FakeLauncher)
    assert view.launcher.running == {s.key for s in view.sessions if s.alive}
    assert view.picker is None
    assert "no past conversations" in view.flash


def test_starting_from_inside_tmux_opens_the_session_beside_caseback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "/tmp/claude")
    monkeypatch.setenv("PATH", "/opt/node/bin:/usr/bin:/bin")
    tmux = FakeTmux({})
    view = launch_view(tmux)
    tmux.own = Pane("%7", "$0", "@2", "/dev/ttys050")
    tmux.layout["%7"] = tmux.own
    tmux.clients, tmux.home = {"/dev/ttys090": "%7"}, "/dev/ttys090"
    view.start_with = NEW[0]
    view.start(fd=0, saved=None)
    [split] = [c for c in tmux.calls if c[0] == "split-window"]
    assert split[5:8] == ["%7", "-c", "/w/alpha"]
    assert split[11:15] == [
        "-e",
        "PATH=/opt/node/bin:/usr/bin:/bin",
        "-e",
        "CLAUDE_CONFIG_DIR=/tmp/claude",
    ]
    assert split[-1].startswith(shlex.quote(shutil.which("sh") or "sh") + " || {")
    assert tmux.staged == "%9"
    assert view.away == "/dev/ttys090"


def test_starting_from_outside_tmux_moves_caseback_there(
    capsys: pytest.CaptureFixture[str],
) -> None:
    moved: list[Start] = []
    view = launch_view()
    loading = threading.Thread(target=lambda: threading.Event().wait(0.2))
    loading.start()
    view._fetch_thread = loading  # a background load, still copying an agent's database

    def move(start: Start) -> bool:
        assert not loading.is_alive()  # finished before this process is replaced
        moved.append(start)
        return False  # as if tmux refused

    view.move = move
    view.start_with = NEW[1]
    view.start(fd=0, saved=None)
    assert [m.cwd for m in moved] == ["/w/beta"]
    out = capsys.readouterr().out
    assert out.index(live.SCREEN_OFF) < out.index(live.SCREEN_ON)  # given back when it failed
    assert view.flash == "couldn't move into tmux"


def test_a_restart_under_way_carries_on_when_moving_into_tmux_fails() -> None:
    tmux = FakeTmux({})
    view = launch_view(tmux)
    under_way = live.Restarting("beta", 4242, "%3", Start("x", "/w/beta"), slow=0.0)
    view.restarting["claude:b"] = under_way
    view.move = lambda _start: False  # as if tmux refused
    view.start_with = NEW[1]
    view.start(fd=0, saved=None)
    assert view.restarting == {"claude:b": under_way}
    keeps = [c for c in tmux.calls if c[:4] == ["set-option", "-p", "-t", "%3"]]
    assert keeps[-1][-2:] == ["remain-on-exit", "on"]  # kept open again for it


def test_starting_with_here_opens_a_tmux_window_and_attaches(
    terminal: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    started: list[FakeProcess] = []

    def popen(args: list[str], env: dict[str, str]) -> FakeProcess:
        started.append(FakeProcess(args, env))
        return started[-1]

    monkeypatch.setattr(subprocess, "Popen", popen)
    tmux = FakeTmux({})
    view = launch_view(tmux)
    view.start_with = NEW[1]
    view.start(fd=0, saved=None)
    assert any(c[0] == "new-session" for c in tmux.calls)  # the fake has no tmux running
    assert [p.args for p in started] == [["tmux", "attach-session", "-t", "$0"]]


def test_with_no_sessions_the_view_says_how_to_start_one(
    terminal: None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    view = launch_view()
    view.load = lambda now: Snapshot(taken_at=now)
    view.refresh(NOW)
    view.draw(0)
    assert "Press n to start a session" in capsys.readouterr().out


def test_before_the_first_load_the_view_says_it_is_loading(
    terminal: None, capsys: pytest.CaptureFixture[str]
) -> None:
    view = launch_view()
    view.snapshot = Snapshot(taken_at=0.0)  # as caseback starts: drawn before any load
    view.draw(0)
    out = capsys.readouterr().out
    assert "Loading your sessions" in out
    assert "Press n to start" not in out  # not "no sessions" while they're loading


def test_inside_tmux_the_back_key_works_from_the_start_and_says_so_once() -> None:
    tmux = FakeTmux({LEDGER: "%1"})
    view = tmux_view(tmux)
    own = tmux.own = Pane("%7", "$0", "@1", "/dev/ttys050")

    def refresh(sessions: object) -> None:
        FakeTmux.refresh(tmux, sessions)
        tmux.layout["%7"] = own
        tmux.clients, tmux.home = {"/dev/ttys090": "%1"}, "/dev/ttys090"  # in the session

    tmux.refresh = refresh  # type: ignore[method-assign]
    view.refresh(NOW)
    view.refresh(NOW)
    assert tmux.bound_for == "/dev/ttys090"
    assert [c[0] for c in tmux.calls].count("bind-key") == 1
    assert view.away == "/dev/ttys090"
    assert tmux.told() == ["caseback: Ctrl-\\ or a click on caseback comes back"]
    view.back()  # a click on caseback...
    view.refresh(NOW)  # ...and back into the session
    assert len(tmux.told()) == 1


def test_unknown_keys_are_never_typed_into_the_picker() -> None:
    r, w = os.pipe()
    os.write(w, b"\x1b[3~\x1b[1;5C")  # Delete, Ctrl-Right
    keys = read_keys(r)
    view = launch_view()
    press(view, "n")
    for key in keys:
        press(view, key)
    assert view.picker is not None
    assert view.picker.typed == ""


@pytest.mark.parametrize("animate", [True, False])
def test_short_permission_waits_show_immediately_without_reordering(
    terminal: None, animate: bool
) -> None:
    view = make_view()
    view.animate = animate
    view.refresh(NOW)
    first, second = [
        replace(s, status=Status.BUSY, started_at=NOW - i, waiting_for=None)
        for i, s in enumerate(view.sessions[:2], 1)
    ]
    view._apply_snapshot(Snapshot(NOW, [first, second]))
    order = [first.key, second.key]
    assert view.draw(0)[0].order == order
    waiting = replace(second, status=Status.WAITING, waiting_for=WaitReason.PERMISSION)
    view._apply_snapshot(Snapshot(NOW + 2, [waiting, first]))
    frame, _ = view.draw(1)
    assert frame.order == order
    assert "needs permission" in "".join(frame.body)
    assert view.sessions[0].status is Status.WAITING
    view._apply_snapshot(Snapshot(NOW + 4, [first, second]))
    assert view.draw(2)[0].order == order
    view._apply_snapshot(Snapshot(NOW + 6, [waiting, first]))
    assert view.draw(3)[0].order == order
    view._apply_snapshot(Snapshot(NOW + 8, [waiting, first]))
    assert view._dirty
    assert view.draw(4)[0].order == order[::-1]
    assert view.selected == first.key
    view._apply_snapshot(Snapshot(NOW + 10, [first, second]))
    assert view.draw(5)[0].order == order[::-1]
    view.back()
    assert view.draw(6)[0].order == order


def test_only_changed_rows_are_repainted_until_resize_or_screen_reentry(
    capsys: pytest.CaptureFixture[str],
) -> None:
    view = make_view()
    view._paint(["header", "busy", "footer"], 80, 3)
    assert capsys.readouterr().out.startswith("\x1b[Hheader")
    view._paint(["header", "busy", "footer"], 80, 3)
    assert not capsys.readouterr().out
    view._paint(["header", "", "footer"], 80, 3)
    assert capsys.readouterr().out == "\x1b[2;1H\x1b[K"
    view._paint(["header", "", "footer"], 90, 3)
    assert capsys.readouterr().out.startswith("\x1b[Hheader")
    view.screen(on=True, fd=-1, saved=None)
    view._paint(["header", "", "footer"], 90, 3)
    assert "\x1b[Hheader" in capsys.readouterr().out


def test_cards_keep_their_order_while_you_move_around(
    terminal: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    view = make_view()
    view.refresh(NOW)
    frame, _ = view.draw(0)
    first = list(frame.order)
    press(view, "j")  # you start browsing
    fresh = list(reversed(first))
    monkeypatch.setattr(
        live, "build", lambda snap, ctx, *, unfiltered: held_build(snap, ctx, fresh)
    )
    frame, _ = view.draw(1)
    assert frame.order == first  # held, though the ranking changed
    view.hold_until = 0.0  # 20 seconds without a key
    frame, _ = view.draw(2)
    assert frame.order == fresh
    press(view, "j")
    view.back()  # back from a session: sorted afresh, whoever needs you most first
    assert view.hold_until == 0.0


def test_coming_back_keeps_the_session_you_were_in_selected(terminal: None) -> None:
    view = make_view()
    view.refresh(NOW)
    frame, _ = view.draw(0)
    last = frame.order[-1]  # not the one that needs you most
    tmux = FakeTmux({last: "%1"})
    view.tmux = tmux
    view.refresh(NOW)
    tmux.staged = "%1"  # beside caseback, and you were in it
    view.back()
    view.draw(1)
    assert view.selected == last
    tmux.staged = None
    view.back(last)  # with --here: the one you jumped to
    assert view.selected == last
    view.back()  # none open: the one that needs you most
    frame, _ = view.draw(2)
    assert view.selected == frame.order[0] != last


def held_build(snap: Snapshot, ctx: Context, fresh: list[str]) -> Frame:
    """`build` as if the sessions now ranked in `fresh` order."""
    frame = build(snap, ctx)
    frame.order = list(ctx.held) or fresh
    return frame


def test_a_held_order_puts_new_sessions_last() -> None:
    agent = DemoAgent(home="/home/dev", started=NOW)
    snap = gather([agent], NOW)
    keys = [s.key for s in snap.sessions]
    ctx = Context(now=NOW, width=100, home="/w", painter=Painter(color=False))
    held = list(reversed(keys[1:]))  # the first one is new since the order was held
    ctx.held = held
    assert build(snap, ctx).order == [*held, keys[0]]


def test_finishing_after_watching_a_background_command_counts_as_done() -> None:
    view = make_view()
    view.refresh(NOW)
    key = view.sessions[0].key
    view._last_status[key] = Status.WATCHING
    view.load = lambda now: Snapshot(
        taken_at=now,
        sessions=[replace(s, status=Status.IDLE) if s.key == key else s
                  for s in gather([DemoAgent(home="/home/dev", started=NOW)], now).sessions],
    )  # fmt: skip
    view.refresh(NOW + 2)
    assert key in view.done


def test_without_tmux_enter_says_once_why_it_shows_details() -> None:
    view = make_view()
    view.no_tmux = "needs tmux (brew install tmux)"
    view.refresh(NOW)
    view.selected = view.sessions[0].key
    press(view, "\r")
    assert view.flash.startswith("jumping into a session needs tmux (brew install tmux), so")
    view.flash = ""
    press(view, "\r")
    press(view, "\r")
    assert view.flash == ""  # once is enough


def test_n_browses_folders_from_where_caseback_started(tmp_path: Path) -> None:
    (tmp_path / "repo" / "src").mkdir(parents=True)
    (tmp_path / "other").mkdir()
    view = launch_view()
    launcher = Launcher([], home=str(tmp_path), here=str(tmp_path / "repo"))

    def choices(folders: Sequence[tuple[str, str]], label: str = "") -> list[Choice]:
        return [Choice(label or cwd, n, cwd, ("sh",)) for cwd, n in folders]

    launcher.choices = choices  # type: ignore[method-assign]
    view.launcher = launcher
    press(view, "n")
    picker = view.picker
    assert picker is not None
    assert picker.typed == "~/repo/"  # where caseback started
    assert [c.label for c in picker.shown] == ["./", "src/"]
    press(view, "left")  # up
    assert picker.typed == "~/"
    assert [c.label for c in picker.shown] == ["./", "other/", "repo/"]
    for key in "re":  # narrows this folder
        press(view, key)
    assert [c.label for c in picker.shown] == ["repo/"]
    press(view, "right")  # into it
    assert picker.typed == "~/repo/"
    press(view, "\x7f")  # Backspace on a folder: up too
    assert picker.typed == "~/"
    press(view, "\t")  # Tab opens like →; on ./ it stays
    assert picker.typed == "~/"
    press(view, "\x12")  # Ctrl-R: recent folders
    assert picker.typed == ""
    assert not picker.browsing
    press(view, "\x12")  # and back to browsing where caseback started
    assert picker.typed == "~/repo/"
    press(view, "down")
    press(view, "\r")
    assert view.start_with is not None
    assert view.start_with.cwd == str(tmp_path / "repo" / "src")


def test_n_asks_which_agent_when_several_can_start_there() -> None:
    view = launch_view()
    folder = Choice("~/repo", "", "/w/repo", ("claude",), (), "claude")
    agents = [
        Choice("Antigravity CLI", "~/repo", "/w/repo", ("agy",), (), "antigravity"),
        Choice("Claude Code", "~/repo", "/w/repo", ("claude",), (), "claude"),
    ]
    view.picker = Picker("Start a new session in", [folder], then=lambda chosen: agents)
    press(view, "\r")
    assert view.picker is not None
    assert view.picker.title == "Start in ~/repo with"
    press(view, "\r")
    assert view.start_with is not None
    assert view.start_with.command == ("agy",)


def test_n_asks_the_model_and_name_then_starts(tmp_path: Path) -> None:
    view = launch_view()
    launcher = Launcher(
        [ClaudeCode(root=tmp_path / "none")], home=str(tmp_path), here=str(tmp_path)
    )
    view.launcher = launcher
    folder = replace(launcher.agents_in(Choice("~", "", str(tmp_path), ("claude",)))[0])
    view.picker = Picker("Start a new session in", [folder], then=lambda chosen: [chosen])
    press(view, "\r")
    picker = view.picker
    assert picker is not None
    assert picker.title.endswith(", on")
    assert view.footer(100, 0, 10).strip().startswith("↑↓ select, or type a model")
    for key in "son":  # narrows to sonnet; what you typed is offered too
        press(view, key)
    assert [c.label for c in picker.shown] == ["sonnet", "son"]
    press(view, "\r")
    assert view.picker is not None
    assert view.picker.title.endswith(", named")
    for key in "docs pass":
        press(view, key)
    assert [c.label for c in view.picker.shown] == ["docs pass"]
    press(view, "\x1b")  # back to the model
    assert view.picker is picker
    press(view, "\r")
    for key in "docs":
        press(view, key)
    press(view, "\r")
    assert view.picker is None
    assert view.start_with is not None
    assert view.start_with.command == ("claude", "--model=sonnet", "--name=docs")


def test_n_starts_straight_away_with_one_agent() -> None:
    view = launch_view()
    folder = Choice("~/repo", "", "/w/repo", ("claude",), (), "claude")
    view.picker = Picker("Start a new session in", [folder], then=lambda chosen: [chosen])
    press(view, "\r")
    assert where_started(view) == (None, folder)


def test_picker_esc_steps_back_from_agent_step_and_ctrl_shortcuts_work() -> None:
    view = launch_view()
    folder = Choice("~/repo/sub", "", "/w/repo/sub", ("claude",), (), "claude")
    agents = [
        Choice("Agent A", "~/repo/sub", "/w/repo/sub", ("a",), (), "a"),
        Choice("Agent B", "~/repo/sub", "/w/repo/sub", ("b",), (), "b"),
    ]
    view.picker = Picker("Start a new session in", [folder], then=lambda chosen: agents)
    press(view, "\r")
    assert view.picker is not None
    assert view.picker.title == "Start in ~/repo/sub with"
    press(view, "\x0e")  # Ctrl-N selects Agent B
    assert view.picker.index == 1
    press(view, "\x10")  # Ctrl-P back to Agent A
    assert view.picker.index == 0
    press(view, "\x1b")  # Esc steps back to folder picker instead of closing
    assert view.picker is not None
    assert view.picker.title == "Start a new session in"
    for ch in "~/repo/sub":
        press(view, ch)
    press(view, "\x17")  # Ctrl-W deletes last segment
    assert view.picker.typed == "~/repo/"
    press(view, "\x15")  # Ctrl-U clears typed text
    assert view.picker.typed == ""
    press(view, "\x1b")  # Esc closes root picker
    assert view.picker is None


def test_picker_keeps_sticky_scroll_window_when_moving_up() -> None:
    view = make_view()
    choices = [Choice(f"item-{i}", "", f"/w/{i}", ("sh",)) for i in range(20)]
    picker = Picker("Pick", choices, index=10)
    view.picker_lines(picker, cols=80, view=8)  # room = 5 rows -> top = 6
    assert picker.top == 6
    picker.index = 9  # move up within visible window [6..10]: top must stay 6
    view.picker_lines(picker, cols=80, view=8)
    assert picker.top == 6
    picker.index = 5  # move above top: scrolls up by 1
    view.picker_lines(picker, cols=80, view=8)
    assert picker.top == 5


def test_compact_mode_help_overlay_and_live_filter(
    terminal: None, capsys: pytest.CaptureFixture[str]
) -> None:
    view = make_view()
    view.refresh(NOW)
    frame, page = view.draw(0)
    full_lines = len(frame.body)

    # Toggle compact mode
    view.handle("c", frame, page)
    assert view.compact
    frame, page = view.draw(1)
    assert len(frame.body) < full_lines

    # Help overlay opens on ? and closes on Esc
    view.handle("?", frame, page)
    assert view.show_help
    view.draw(2)
    assert "Keyboard shortcuts" in capsys.readouterr().out
    view.handle("\x1b", frame, page)
    assert not view.show_help

    # Live filter narrows sessions, Enter keeps it, Esc clears it
    view.handle("/", frame, page)
    for ch in "ledger":
        view.handle(ch, frame, page)
    view.handle("\r", frame, page)
    assert not view.filtering
    assert view.filter_text == "ledger"
    frame, page = view.draw(3)
    assert len(frame.order) == 1
    view.handle("\x1b", frame, page)
    assert view.filter_text == ""
    frame, page = view.draw(4)
    assert len(frame.order) == 6


def test_async_refresh_delivers_snapshot() -> None:
    view = make_view()
    view._start_async_refresh(NOW)
    assert view._fetch_thread is not None
    view._fetch_thread.join(timeout=2)
    assert view._consume_async_refresh()
    assert len(view.sessions) == 6
    assert not view._consume_async_refresh()


def test_the_screen_never_shares_objects_with_an_adapter() -> None:
    # adapters keep updating the objects they hand out, from the background load
    agent = DemoAgent(home="/home/dev", started=NOW)
    handed_out: list[Snapshot] = []

    def load(now: float) -> Snapshot:
        handed_out.append(gather([agent], now))
        return handed_out[-1]

    view = LiveView(load, Painter(color=False), interval=2, bell=False, context_window=0)
    view.refresh(NOW)
    view._start_async_refresh(NOW)
    assert view._fetch_thread is not None
    view._fetch_thread.join(timeout=2)
    assert view._consume_async_refresh()
    for theirs in handed_out:
        for mine, original in zip(view.sessions, theirs.sessions, strict=True):
            assert mine is not original
            if original.activity is not None:
                assert mine.activity is not original.activity
                assert mine.activity is not None
                assert mine.activity.recent is not original.activity.recent


def test_a_background_load_never_lands_on_top_of_a_newer_one() -> None:
    started, release = threading.Event(), threading.Event()
    calls: list[float] = []

    def load(now: float) -> Snapshot:
        calls.append(now)
        if len(calls) == 1:  # the background one: slow
            started.set()
            release.wait(2)
        return Snapshot(taken_at=now)

    view = LiveView(load, Painter(color=False), interval=2, bell=False, context_window=0)
    view._start_async_refresh(1.0)
    started.wait(2)
    threading.Timer(0.05, release.set).start()
    view.refresh(2.0)  # waits for the background load, never runs beside it
    assert calls == [1.0, 2.0]
    assert view.snapshot.taken_at == 2.0
    assert not view._consume_async_refresh()  # the older one is dropped
    assert view.snapshot.taken_at == 2.0


def test_coming_back_counts_with_help_or_the_filter_open() -> None:
    for opener in ("?", "/"):
        view = make_view()
        view.refresh(NOW)
        press(view, opener)
        view.away = "/dev/ttys001"
        press(view, "focus")
        assert view.away is None
        assert view.show_help or view.filtering  # still open: focus isn't a key


def test_without_animation_a_refresh_with_no_news_draws_nothing() -> None:
    agent = DemoAgent(home="/home/dev", started=NOW)
    view = LiveView(
        lambda now: gather([agent], NOW), Painter(color=False),
        interval=2, bell=False, context_window=0, animate=False,
    )  # fmt: skip
    view.refresh(NOW)
    view._dirty = False
    view.refresh(NOW)  # the same sessions again
    assert not view._dirty
    view._quiet_until = 0.0  # a minute on: times have moved
    view.refresh(NOW)
    assert view._dirty


def closing_view() -> tuple[LiveView, list[str]]:
    asked: list[str] = []

    def close(session: Session) -> str | None:
        asked.append(session.key)
        return None

    view = make_view()
    view.close = close
    view.refresh(NOW)
    return view, asked


def ask(view: LiveView, key: str) -> None:
    """Select a card, press X, and draw the question, as the live view would."""
    view.selected = key
    press(view, "X")
    assert view.confirming == key
    view.footer(100, 0, 10)


def test_x_closes_the_selected_session_only_after_yes() -> None:
    view, asked = closing_view()
    target = view.sessions[0]
    ask(view, target.key)
    assert target.label in view.close_question()
    press(view, "n")  # anything but y keeps it
    assert asked == []
    assert view.flash == "kept it"

    ask(view, target.key)
    press(view, "Y")  # only a lowercase y: a shifted one is likely a stray key
    assert asked == []
    ask(view, target.key)
    press(view, "y")
    assert asked == [target.key]
    assert view.flash.startswith("closing")


def test_a_y_typed_ahead_or_pasted_with_the_x_is_not_an_answer() -> None:
    view, asked = closing_view()
    view.selected = view.sessions[0].key
    for key in "PROXY":  # pasted into caseback's pane by mistake
        press(view, key)
    assert asked == []
    assert view.confirming == view.sessions[0].key  # still asking, once it's on screen
    view.footer(100, 0, 10)
    press(view, "n")
    assert asked == []


def test_the_answer_is_for_the_process_that_was_asked_about() -> None:
    view, asked = closing_view()
    target = view.sessions[0]
    ask(view, target.key)
    moved = replace(target, pid=99999)  # the same conversation, now another process
    view.snapshot = replace(view.snapshot, sessions=[moved, *view.sessions[1:]])
    press(view, "y")
    assert asked == []
    assert "changed" in view.flash


def test_two_processes_on_one_conversation_are_not_closed_from_here() -> None:
    view, _ = closing_view()
    target = view.sessions[0]
    twin = replace(target, pid=target.pid + 1)
    view.snapshot = replace(view.snapshot, sessions=[target, twin, *view.sessions[1:]])
    view.selected = target.key
    press(view, "X")
    assert view.confirming is None
    assert "share" in view.flash


def test_looking_away_or_the_session_ending_drops_the_question() -> None:
    view, asked = closing_view()
    target = view.sessions[0]
    ask(view, target.key)
    press(view, "blur")
    assert view.confirming is None
    ask(view, target.key)
    view._apply_snapshot(replace(view.snapshot, sessions=view.sessions[1:]))
    assert view.confirming is None
    assert view.flash == "that session ended"
    press(view, "y")  # the next key is a key again, not an answer
    assert asked == []


def test_a_closed_session_going_away_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    view, _ = closing_view()
    gone, stays = view.sessions[0], view.sessions[1]
    view.closing = {gone.key: ("Gone", NOW + 60), stays.key: ("Stays", 0.0)}
    view._apply_snapshot(replace(view.snapshot, sessions=view.sessions[1:]))
    assert view.closing == {}
    assert "still running" in view.flash  # the one that didn't go, said last


def test_busy_sessions_are_named_as_working_in_the_question() -> None:
    view, _ = closing_view()
    busy = next(s for s in view.sessions if s.status is Status.BUSY)
    ask(view, busy.key)
    assert "It is working." in view.close_question()


def test_closing_is_off_in_the_demo_and_for_ended_sessions() -> None:
    view = make_view()
    view.refresh(NOW)
    view.selected = view.sessions[0].key
    press(view, "X")
    assert view.confirming is None
    assert view.flash == "closing sessions is off here"


def test_a_refusal_is_said_and_nothing_is_tracked() -> None:
    view, _ = closing_view()
    view.close = lambda session: "it belongs to the app that started it: close it there"
    ask(view, view.sessions[0].key)
    press(view, "y")
    assert view.closing == {}
    assert "belongs to the app" in view.flash


# ── restarting a session ─────────────────────────────────────────────────────
def restarting_view(
    tmp_path: Path, pane_state: str = "1\tsh -c x"
) -> tuple[LiveView, list[str], FakeServer]:
    """A view whose running sessions each have a tmux pane, in folders that exist."""
    view, closed = closing_view()
    view.restart = lambda s: (["true"], ("CLAUDE_CONFIG_DIR",))
    ttys = {s.pid: f"/dev/ttys{100 + i}" for i, s in enumerate(view.sessions)}
    server = FakeServer(
        [f"%{i}\t$0\t@{i}\t{tty}\t0\tw" for i, tty in enumerate(ttys.values(), 1)],
        pane_state=pane_state,
    )
    view.tmux = Tmux(
        run=server, ttys=lambda pids: {p: ttys[p] for p in pids if p in ttys}, tty="/dev/ttys050"
    )
    here = [replace(s, cwd=str(tmp_path)) for s in view.sessions]
    view._apply_snapshot(replace(view.snapshot, sessions=here))
    view.pid_alive = lambda pid: any(s.pid == pid for s in view.sessions)  # gone once unlisted
    return view, closed, server


def ask_restart(view: LiveView, key: str) -> None:
    view.selected = key
    press(view, "R")
    assert view.confirming == key
    view.footer(100, 0, 10)


def idle(view: LiveView) -> Session:
    return next(s for s in view.sessions if s.status is Status.IDLE)


def swapped(view: LiveView, new: Session) -> Snapshot:
    """The view's snapshot with `new` in place of the session with its key."""
    return replace(view.snapshot, sessions=[new if s.key == new.key else s for s in view.sessions])


def test_r_restarts_a_session_in_its_own_pane(tmp_path: Path) -> None:
    view, closed, server = restarting_view(tmp_path)
    target = replace(idle(view), update="2.1.341")
    view._apply_snapshot(swapped(view, target))
    ask_restart(view, target.key)
    assert view.close_question().startswith(f"Restart {target.label} on 2.1.341?")
    press(view, "y")
    assert closed == [target.key]
    pane = view.tmux.panes[target.key].id if view.tmux else ""
    assert ["set-option", "-p", "-t", pane, "remain-on-exit", "on"] in server.calls
    assert view.flash.startswith("restarting")
    assert "respawn-pane" not in server.commands()  # not until its process has gone

    gone = [s for s in view.sessions if s.key != target.key]
    view._apply_snapshot(replace(view.snapshot, sessions=gone))
    [respawn] = [c for c in server.calls if c[0] == "respawn-pane"]
    assert "-k" not in respawn  # the pane was dead: nothing there to end
    assert respawn[respawn.index("-c") + 1] == str(tmp_path)
    assert respawn[-3:-1] == ["sh", "-c"]
    assert respawn[-1].startswith(shlex.quote("/"))
    assert ["set-option", "-p", "-t", pane, "-u", "remain-on-exit"] in server.calls
    assert view.flash == f"restarted {target.label}"
    assert view.restarting == {}


def test_a_restart_waits_for_the_old_process_not_the_conversation(tmp_path: Path) -> None:
    view, _, server = restarting_view(tmp_path)
    target = idle(view)
    ask_restart(view, target.key)
    press(view, "y")
    view._apply_snapshot(view.snapshot)  # still running
    assert "respawn-pane" not in server.commands()
    again = replace(target, pid=target.pid + 7)  # the same conversation, a new process
    view._apply_snapshot(swapped(view, again))
    assert "respawn-pane" in server.commands()


def test_a_pane_where_your_shell_runs_is_left_and_a_new_window_opens(tmp_path: Path) -> None:
    view, _, server = restarting_view(tmp_path, pane_state="0\tzsh")
    target = idle(view)
    ask_restart(view, target.key)
    press(view, "y")
    view._apply_snapshot(replace(view.snapshot, sessions=view.sessions[:0]))
    assert "respawn-pane" not in server.commands()
    [window] = [c for c in server.calls if c[0] == "new-window"]
    assert window[:3] == ["new-window", "-d", "-t"]  # nobody is switched to it
    assert view.flash == f"restarted {target.label} in a new tmux window"


def test_a_session_slow_to_end_is_restarted_once_it_has(tmp_path: Path) -> None:
    view, _, server = restarting_view(tmp_path)
    target = idle(view)
    ask_restart(view, target.key)
    press(view, "y")
    view.restarting[target.key] = replace(view.restarting[target.key], slow=1.0)
    view._apply_snapshot(view.snapshot)
    assert "taking a while" in view.flash
    view.flash = ""
    view._apply_snapshot(view.snapshot)
    assert view.flash == ""  # said once
    assert "respawn-pane" not in server.commands()
    view._apply_snapshot(replace(view.snapshot, sessions=[]))
    assert "respawn-pane" in server.commands()


def test_a_restart_waits_until_the_process_itself_has_gone(tmp_path: Path) -> None:
    view, _, server = restarting_view(tmp_path)
    target = idle(view)
    ask_restart(view, target.key)
    press(view, "y")
    still_there = {target.pid}
    view.pid_alive = lambda pid: pid in still_there
    view._apply_snapshot(replace(view.snapshot, sessions=[]))  # its record went first
    assert "respawn-pane" not in server.commands()
    still_there.clear()
    view._apply_snapshot(replace(view.snapshot, sessions=[]))
    assert "respawn-pane" in server.commands()


def test_quitting_mid_restart_lets_its_pane_close_as_usual(tmp_path: Path) -> None:
    view, _, server = restarting_view(tmp_path)
    ask_restart(view, idle(view).key)
    press(view, "y")
    view.let_go()
    assert server.calls[-1][-2:] == ["-u", "remain-on-exit"]
    assert view.restarting == {}


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"status": Status.BUSY}, "working"),
        ({"cwd": "/no/such/folder"}, "folder has gone"),
    ],
)
def test_r_refuses_what_it_cant_restart(
    tmp_path: Path, change: dict[str, object], reason: str
) -> None:
    view, closed, _ = restarting_view(tmp_path)
    target = replace(idle(view), **change)  # type: ignore[arg-type]
    view.snapshot = swapped(view, target)
    view.selected = target.key
    press(view, "R")
    assert view.confirming is None
    assert reason in view.flash
    assert closed == []


def test_r_restarts_a_watching_session_after_saying_its_watch_stops(tmp_path: Path) -> None:
    """Some sessions always have a command running (a watch on a site, say), so they
    never stop watching: R offers to restart them, saying what goes."""
    view, closed, _ = restarting_view(tmp_path)
    target = replace(idle(view), status=Status.WATCHING)
    view.snapshot = swapped(view, target)
    ask_restart(view, target.key)
    assert "what it left running stops" in view.close_question()
    press(view, "y")
    assert closed == [target.key]


def test_r_refuses_a_session_outside_tmux_or_with_its_agents_running(tmp_path: Path) -> None:
    view, closed, _ = restarting_view(tmp_path)
    plain = idle(view)
    with_agents = next(s for s in view.sessions if s.activity and s.activity.agents_running)
    view.snapshot = swapped(view, replace(with_agents, status=Status.IDLE))
    view.selected = with_agents.key
    press(view, "R")
    assert view.confirming is None
    assert "working" in view.flash
    assert view.tmux is not None
    view.tmux.panes = {}
    view.selected = plain.key
    press(view, "R")
    assert view.confirming is None
    assert "isn't in a tmux pane" in view.flash
    view.restart = lambda s: None
    view.tmux = None
    press(view, "R")
    assert view.confirming is None
    assert closed == []


def test_r_says_why_its_agent_wont_restart_a_session(tmp_path: Path) -> None:
    view, closed, _ = restarting_view(tmp_path)
    view.restart = lambda s: "caseback doesn't know which conversation it's on yet"
    view.selected = idle(view).key
    press(view, "R")
    assert view.confirming is None
    assert "doesn't know which conversation" in view.flash
    assert closed == []


def test_r_warns_that_a_waiting_question_goes(tmp_path: Path) -> None:
    view, _, _ = restarting_view(tmp_path)
    waiting = next(s for s in view.sessions if s.status is Status.WAITING)
    ask_restart(view, waiting.key)
    assert "what it asked goes" in view.close_question()
    press(view, "n")
    assert view.flash == "kept it"


def test_a_failed_close_doesnt_leave_the_pane_kept_open(tmp_path: Path) -> None:
    view, _, server = restarting_view(tmp_path)
    view.close = lambda s: "its process isn't the session's any more"
    ask_restart(view, idle(view).key)
    press(view, "y")
    assert view.flash.startswith("didn't restart")
    assert server.calls[-1][-2:] == ["-u", "remain-on-exit"]
    assert view.restarting == {}


def test_the_footer_says_when_sessions_can_update(tmp_path: Path, terminal: None) -> None:
    view, _, _ = restarting_view(tmp_path)
    view.launcher = Launcher([], "/w", "/w")
    updated = [replace(s, update="2.1.341") for s in view.sessions]
    view.snapshot = replace(view.snapshot, sessions=updated)
    restartable = [s for s in updated if s.status is not Status.BUSY]
    assert f"↑ {len(restartable)} can update (R)" in view.footer(120, 0, 10)
    assert "q quit" in view.footer(120, 0, 10)  # the usual keys stay


def test_r_end_to_end_on_a_throwaway_tmux_server(real_tmux: Run, tmp_path: Path) -> None:
    """A stub agent that, like Claude Code, drops its record as soon as it's asked to
    stop, then takes a moment to exit: the pane is only reused once it has."""
    run = real_tmux
    stub = 'trap "sleep 1; exit 143" TERM; while :; do sleep 0.1; done'
    made = run(["new-session", "-d", "-P", "-F", "#{pane_id}\t#{pane_pid}", "-c", str(tmp_path),
                "sh", "-c", tmux_module.shell_line(["sh", "-c", stub]) or ""])  # fmt: skip
    assert made is not None
    pane, wrapper = made.strip().split("\t")
    assert wait_for(lambda: bool(children(wrapper)))
    [pid] = children(wrapper)
    session = Session(
        agent="x", agent_name="X", session_id="s1", pid=pid, cwd=str(tmp_path),
        status=Status.IDLE, raw_status="idle", alive=True, started_at=NOW, status_since=NOW,
    )  # fmt: skip
    listed = [session]

    def close(s: Session) -> str | None:
        os.kill(s.pid, signal.SIGTERM)
        listed.clear()  # its record goes at once; its process a second later
        return None

    view = LiveView(
        lambda now: Snapshot(taken_at=now, sessions=list(listed)), Painter(color=False),
        interval=2, bell=False, context_window=0, tmux=Tmux(run=run, tty=None), close=close,
        restart=lambda s: (["sh", "-c", "echo restarted; sleep 30"], ()),
    )  # fmt: skip
    view.refresh(NOW)
    assert view.tmux is not None
    assert view.tmux.panes == {session.key: view.tmux.layout[pane]}
    ask_restart(view, session.key)
    asked = time.monotonic()
    press(view, "y")

    def started() -> bool:
        view.refresh(NOW)
        return "restarted" in pane_format(run, pane, "#{pane_start_command}")

    assert wait_for(started)
    assert not process.pid_alive(pid)  # the old process had gone
    assert time.monotonic() - asked > 0.8  # waited for it: it took a second to exit
    assert pane_format(run, pane, "#{pane_dead}") == "0"
    assert pane_format(run, pane, "#{remain-on-exit}") in ("", "off")  # let go again
    assert view.flash == "restarted s1"


def test_d_closes_every_idle_session_youve_seen_after_yes() -> None:
    view, asked = closing_view()
    view.memory = lambda pids: dict.fromkeys(pids, 700 * 1024**2)
    idle = [s for s in view.sessions if s.status is Status.IDLE and s.alive]
    assert idle  # the demo has some
    press(view, "D")
    assert view.confirming == live.CLOSE_IDLE
    view.footer(100, 0, 10)
    question = view.close_question()
    n = len(idle)
    assert question.startswith(f"Close {n} idle session{'s' if n > 1 else ''}, using ")
    assert question.index("y closes") < min(question.index(s.label) for s in idle)
    assert all(s.label in question for s in idle)
    press(view, "n")
    assert (asked, view.flash) == ([], "kept them" if n != 1 else "kept it")

    press(view, "D")
    view.footer(100, 0, 10)
    press(view, "y")
    assert sorted(asked) == sorted(s.key for s in idle)
    assert view.flash.startswith(f"closing {n} idle")
    press(view, "D")
    assert view.flash == "no idle sessions you've seen"  # all closing already


def test_d_leaves_idle_sessions_you_havent_seen() -> None:
    view = finished_view()
    view.close = lambda s: None
    assert DOCS in view.done
    assert DOCS not in {s.key for s in view.idle_to_close()}
    view.done = set()  # looked at
    assert DOCS in {s.key for s in view.idle_to_close()}


def test_d_skips_a_session_that_changed_before_yes() -> None:
    view, asked = closing_view()
    view.memory = lambda pids: {}
    press(view, "D")
    view.footer(100, 0, 10)
    assert "using" not in view.close_question()  # memory unknown: not said
    first = view._idle[0][0]
    changed = [_with_status(s, Status.BUSY) if s.key == first else s for s in view.sessions]
    # adapter reports BUSY before the next periodic refresh: pressing y must still skip it
    view.load = lambda now: Snapshot(now, sessions=changed)
    press(view, "y")
    assert first not in asked
    if len(view._idle) > 1:
        assert "kept 1 that changed meanwhile" in view.flash


def test_d_skips_a_session_that_became_done_or_duplicated_and_uses_singular() -> None:
    view, asked = closing_view()
    only_idle = [s for s in view.sessions if s.status is Status.IDLE and s.alive][:1]
    view.load = lambda now: Snapshot(now, sessions=only_idle)
    view.refresh(NOW)
    press(view, "D")
    view.footer(100, 0, 10)
    question = view.close_question()
    assert "Close 1 idle session" in question
    assert "y closes it (r brings it back), any other key keeps it:" in question
    press(view, "n")
    assert view.flash == "kept it"

    press(view, "D")
    view.footer(100, 0, 10)
    view.done.add(only_idle[0].key)  # finished new work meanwhile
    press(view, "y")
    assert asked == []

    view.done.clear()
    press(view, "D")
    view.footer(100, 0, 10)
    dup = [only_idle[0], replace(only_idle[0], pid=9999)]
    view.load = lambda now: Snapshot(now, sessions=dup)
    press(view, "y")
    assert asked == []


def test_a_and_h_open_smart_ask_and_second_opinion_handoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from caseback import gitdiff
    from caseback.agents.claude import ClaudeCode
    from caseback.agents.codex import CodexCLI
    from caseback.model import Activity

    monkeypatch.setattr("caseback.route.shutil.which", lambda b: f"/bin/{b}")
    proj = tmp_path / "app"
    proj.mkdir()
    parent = Session(
        "claude", "Claude Code", "p1", 10, str(proj), Status.IDLE, "idle", True, NOW - 600, NOW,
        title="Fix auth", activity=Activity(git_branch="feat/auth"),
    )  # fmt: skip
    limits = [
        UsageLimits("claude", "Claude Code", NOW, (LimitWindow("5h", 88.0, NOW + 3600),)),
        UsageLimits("codex", "Codex CLI", NOW, (LimitWindow("5h", 15.0, NOW + 3600),)),
    ]
    view = make_view()
    view.tmux = FakeTmux({parent.key: "%1"})
    view.launcher = Launcher([ClaudeCode(), CodexCLI()], home=str(tmp_path), here=str(proj))
    # read when `H` opens, though no card's details were ever open
    view.git = gitdiff.Watcher(lambda _f: gitdiff.Changes({"auth.py": (10, 2)}, ("test_auth.py",)))
    view.load = lambda now: Snapshot(now, sessions=[parent], limits=limits)
    view.refresh(NOW)
    view.selected = parent.key

    # `a` opens smart ask, routes around hot Claude to Codex, Tab cycles role, Enter starts
    press(view, "a")
    assert view.ask_box is not None
    assert view.ask_box.role == "default"
    press(view, "\t")
    assert view.ask_box.role == "code"
    for ch in "Add tests":
        press(view, ch)
    rendered = "\n".join(view.ask_lines(view.ask_box, 100, 20))
    assert "Codex CLI" in rendered
    assert "Add tests" in rendered
    press(view, "\r")
    assert view.ask_box is None
    assert view.start_with is not None
    assert view.start_with.agent == "codex"
    assert view.start_with.role == "code"
    assert view.start_with.command[-2:] == ("--", "Add tests")

    # `H` opens second-opinion handoff excluding Claude, defaulting to review + git diff brief
    view.start_with = None
    press(view, "H")
    assert view.ask_box is not None
    assert view.ask_box.role == "review"
    assert view.ask_box.parent == parent.key
    press(view, "\x07")  # a second opinion must see uncommitted edits
    assert not view.ask_box.worktree
    assert view.ask_box.exclude_agents == frozenset({"claude"})
    assert "1 file +10 -2, 1 new" in view.ask_box.prompt
    press(view, "\r")
    assert view.start_with is not None
    assert view.start_with.agent == "codex"
    assert view.start_with.parent == parent.key
    assert "--sandbox=read-only" in view.start_with.command


def test_pasting_multiline_text_into_ask_box_does_not_submit_or_quit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from caseback.agents.claude import ClaudeCode

    monkeypatch.setattr("caseback.route.shutil.which", lambda b: f"/bin/{b}")
    view = make_view()
    view.tmux = FakeTmux({})
    view.launcher = Launcher([ClaudeCode()], home=str(tmp_path), here=str(tmp_path))
    view.refresh(NOW)
    frame = build(view.snapshot, Context(now=NOW, width=100, home="/w", painter=view.painter))

    # bracketed paste with newline and `q` stays inside AskBox and never quits caseback
    view.open_ask()
    assert view.ask_box is not None
    pasted = ["paste_start", *list("line one\nquit now"), "paste_end"]
    assert view.handle_keys(pasted, frame, 10) is True
    assert view.ask_box is not None
    assert view.ask_box.prompt == "line one quit now"

    # raw multi-line paste without bracketed-paste delimiters also stays inside AskBox
    view.ask_box.prompt = ""
    assert view.handle_keys(list("first\nq second"), frame, 10) is True
    assert view.ask_box is not None
    assert view.ask_box.prompt == "first q second"


@pytest.mark.parametrize("cut", [1, 2, 3, 4, 5])  # through `\x1b[201~` at each byte
def test_a_paste_whose_end_a_read_cuts_in_two_still_ends(
    cut: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    monkeypatch.setattr("caseback.ui.live.READ_AHEAD_SECONDS", 2.0)  # however slow the machine

    end = b"\x1b[201~"
    first = b"\x1b[200~" + b"x" * 10 + end[:cut]
    r, w = os.pipe()
    os.write(w, first)
    later = threading.Timer(0.01, lambda: os.write(w, end[cut:] + b"q"))
    later.start()
    try:
        keys = read_keys(r)
    finally:
        later.join()
    assert keys == ["paste_start", *"x" * 10, "paste_end", "q"]


@pytest.mark.parametrize(
    ("data", "short"),
    [
        (b"abc", False),
        (b"\x1b[A", False),
        (b"ab\x1b[20", True),
        (b"ab\x1b[", True),
        (b"ab\x1bO", True),
        ("é".encode(), False),
        ("é".encode()[:1], True),
        (b"x" + "😀".encode()[:3], True),
        (b"x" + "😀".encode(), False),
    ],
)
def test_a_read_cut_short_is_recognised(data: bytes, short: bool) -> None:
    assert _cut_short(data) is short


def test_esc_ends_a_paste_whose_end_never_came(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from caseback.agents.claude import ClaudeCode

    monkeypatch.setattr("caseback.route.shutil.which", lambda b: f"/bin/{b}")
    view = make_view()
    view.tmux = FakeTmux({})
    view.launcher = Launcher([ClaudeCode()], home=str(tmp_path), here=str(tmp_path))
    view.refresh(NOW)
    frame = build(view.snapshot, Context(now=NOW, width=100, home="/w", painter=view.painter))
    view.open_ask()
    assert view.handle_keys(["paste_start", *"half a paste"], frame, 10) is True
    assert view.handle_keys(["\x1b"], frame, 10) is True  # ends the paste, not the box
    assert view.ask_box is not None
    assert view.ask_box.prompt == "half a paste"
    assert view.handle_keys(["\x1b"], frame, 10) is True  # and now keys work again
    assert view.ask_box is None


def test_the_ask_box_refuses_a_prompt_too_large_to_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from caseback.agents.base import MAX_PROMPT_BYTES
    from caseback.agents.claude import ClaudeCode

    monkeypatch.setattr("caseback.route.shutil.which", lambda b: f"/bin/{b}")
    view = make_view()
    view.tmux = FakeTmux({})
    view.launcher = Launcher([ClaudeCode()], home=str(tmp_path), here=str(tmp_path))
    view.refresh(NOW)
    frame = build(view.snapshot, Context(now=NOW, width=100, home="/w", painter=view.painter))
    view.open_ask()
    assert view.ask_box is not None
    view.ask_box.prompt = "x" * (MAX_PROMPT_BYTES + 1)
    assert view.handle_keys(["\r"], frame, 10) is True
    assert view.ask_box is not None
    assert view.start_with is None


def test_every_help_row_fits_an_80_column_terminal() -> None:
    view = make_view()
    for line in view.help_lines(80, 100):
        assert width(line) <= 80
        assert "…" not in line, line


def test_auto_new_session_preview_override_and_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from caseback.agents.codex import CodexCLI
    from caseback.config import load_config

    monkeypatch.setattr(shutil, "which", lambda cmd: f"/bin/{cmd}")
    path = tmp_path / "config.toml"
    path.write_text("[providers.claude]\nplan='Team'\nmodel='opus'")
    view = launch_view()
    view.routing_config = load_config(path)
    launcher = Launcher([ClaudeCode(), CodexCLI()], home=str(tmp_path), here=str(tmp_path))
    for agent in launcher.agents:
        monkeypatch.setattr(agent, "recent", lambda limit: [])
    view.launcher = launcher
    press(view, "n")
    press(view, "\r")
    picker = view.picker
    assert picker
    assert picker.shown[0].label == "Auto"
    press(view, "\r")
    box = view.ask_box
    assert box
    assert not view.picker
    text = "\n".join(view.ask_lines(box, 110, 20))
    assert "Claude Code (opus) · Team" in text
    assert "Optional task" in text
    press(view, "\x1b")
    assert view.picker is picker
    assert not view.ask_box
    press(view, "\r")
    press(view, "down")
    for key in "Add tests":
        press(view, key)
    assert view.ask_box
    assert "your pick · Codex CLI" in "\n".join(view.ask_lines(view.ask_box, 100, 20))
    # Codex jumps to first place. An explicit choice should follow it.
    now = time.time()
    view.snapshot.limits = [
        UsageLimits("codex", "Codex CLI", now, (LimitWindow("5h", 5, now + 3600),))
    ]
    assert "your pick · Codex CLI" in "\n".join(view.ask_lines(view.ask_box, 100, 20))
    press(view, "\r")
    choice = view.start_with
    assert choice
    assert choice.cwd == str(tmp_path)
    assert choice.agent == "codex"
    assert choice.command[-2:] == ("--", "Add tests")


def test_auto_launch_empty_without_preview_placeholder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(shutil, "which", lambda cmd: f"/bin/{cmd}")
    view = launch_view()
    agent = ClaudeCode()
    monkeypatch.setattr(agent, "recent", lambda limit: [])
    view.launcher = Launcher([agent], home=str(tmp_path), here=str(tmp_path))
    for key in ("n", "\r", "\r", "\t", "\t", "\r"):
        press(view, key)
    assert view.start_with
    assert view.start_with.role == "review"
    assert view.start_with.command == ("claude", "--model=opus", "--permission-mode=plan")


def test_auto_refresh_cannot_silently_switch_provider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from caseback.agents.codex import CodexCLI

    monkeypatch.setattr(shutil, "which", lambda cmd: f"/bin/{cmd}")
    view = launch_view()
    view.launcher = Launcher([ClaudeCode(), CodexCLI()], home=str(tmp_path), here=str(tmp_path))
    box = live.AskBox("Auto", str(tmp_path), ("code",), prompt="fix it", back=Picker("Start", []))
    view.ask_box = box
    view.ask_lines(box, 100, 20)
    now = time.time()
    view.snapshot.limits = [
        UsageLimits("claude", "Claude Code", now, (LimitWindow("5h", 100, now + 3600),))
    ]
    press(view, "\r")
    assert not view.start_with
    assert "changed" in view.flash
    view.ask_lines(box, 100, 20)
    press(view, "\r")
    assert view.start_with
    assert view.start_with.agent == "codex"


def test_message_composer_pins_session_and_paste_cannot_send(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from caseback.config import RoutingConfig

    view = launch_view()
    recipient = view.sessions[0]
    view.selected = recipient.key
    press(view, "m")
    assert not view.ask_box
    assert "off" in view.flash
    view.routing_config = RoutingConfig(send_enabled=True)
    monkeypatch.setattr(view.messages, "readiness", lambda *args: "")
    sent = []
    monkeypatch.setattr(
        view.messages, "submit", lambda target, body, load: sent.append((target.key, body))
    )
    press(view, "m")
    box = view.ask_box
    assert box is not None
    assert box.recipient is recipient
    view.selected = view.sessions[1].key
    for key in ["paste_start", "q", "\r", "x", "paste_end"]:
        press(view, key)
    assert box.prompt == "q x"
    assert not sent
    assert recipient.label in "\n".join(view.ask_lines(box, 120, 10))
    press(view, "\r")
    assert sent == [(recipient.key, "q x")]
    assert view.ask_box is None
    press(view, "M")
    assert view.messages.history == []
    press(view, "\x1b")
    assert view.messages.history is None


def test_footer_keeps_normal_help_when_send_is_off_and_fits_80_cols_when_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from caseback.config import RoutingConfig

    view = launch_view()
    view.selected = view.sessions[0].key
    off_footer = view.footer(110, 0, 20)
    assert "m message" not in off_footer
    assert "space details" in off_footer

    view.routing_config = RoutingConfig(send_enabled=True)
    monkeypatch.setattr(view.messages, "readiness", lambda *args: "busy")
    wide = view.footer(116, 0, 20)
    assert "m message unavailable" in wide
    assert "? help" in wide
    assert "q quit" in wide

    narrow = view.footer(80, 0, 20)
    assert "m message unavailable" in narrow
    assert "? help" in narrow
    assert "q quit" in narrow
    assert width(narrow) <= 80


def test_messages_readiness_caches_per_snapshot_and_handles_edge_cases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from caseback import send
    from caseback.ui.messages import Messages

    messages = Messages()
    base = launch_view().sessions[0]
    first = replace(base, session_id="a", pid=101, alive=True, status=Status.IDLE)
    second = replace(base, session_id="b", pid=102, alive=True, status=Status.IDLE)
    closed = replace(base, session_id="c", pid=103, alive=False, status=Status.EXITED)
    dup_a = replace(base, session_id="d", pid=104, alive=True, status=Status.IDLE)
    dup_b = replace(base, session_id="d", pid=105, alive=True, status=Status.IDLE)
    snap = Snapshot(100.0, sessions=[first, second, closed, dup_a, dup_b])
    tmux = FakeTmux({})

    calls: list[str] = []

    def fake_readiness(
        target: Session,
        runner: Tmux,
        *,
        several_lines: bool,
        now: float,
        in_fg: object,
    ) -> tuple[None, send.NotReady | None]:
        calls.append(target.key)
        return None, (send.NotReady("busy", True) if target.key == second.key else None)

    monkeypatch.setattr(send, "readiness", fake_readiness)
    assert messages.readiness(snap, first, tmux) == ""
    assert messages.readiness(snap, second, tmux) == "busy"
    assert messages.readiness(snap, first, tmux) == ""  # still cached for same snapshot
    assert calls == [first.key, second.key]
    assert messages.readiness(snap, closed, tmux) == "session closed"
    assert messages.readiness(snap, dup_a, tmux) == "session open in multiple processes"

    next_snap = Snapshot(101.0, sessions=[first, second])
    assert messages.readiness(next_snap, first, tmux) == ""
    assert calls == [first.key, second.key, first.key]


def test_messages_submit_reports_reply_failure_and_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from caseback import config, send
    from caseback.ui.messages import Messages

    messages = Messages()
    target = replace(launch_view().sessions[0], title="Build API", alive=True, status=Status.IDLE)
    outcomes: list[send.SendResult | Exception] = [
        send.SendResult("done", 0, "done", target, response="All set"),
        send.SendResult("failed", 1, "pane is busy", target),
        RuntimeError("boom"),
    ]

    def fake_send(*args: object, **kwargs: object) -> send.SendResult:
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(config, "load_config", lambda: config.RoutingConfig(send_enabled=True))
    monkeypatch.setattr(send, "send", fake_send)

    for expected in ("Reply from Build API · M history", "pane is busy", "Delivery uncertain"):
        messages.submit(target, "status?", lambda now: Snapshot(now, [target]))
        assert expected in messages.notices.get(timeout=2)


def test_messages_history_wraps_scrolls_and_preserves_scroll_on_background_refresh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from caseback import messaging
    from caseback.ui.messages import Messages

    painter = Painter(color=False)
    messages = Messages()

    # Empty state wraps cleanly even on narrow terminals.
    messages.open_history()
    empty_lines = messages.history_lines(painter, cols=40, view=6)
    assert len(empty_lines) > 2
    assert all("…" not in line for line in empty_lines)

    rows = [
        {
            "time": "2026-12-14 10:00:00",
            "id": f"m{i}",
            "sender": "terminal",
            "session_key": f"claude:s{i}",
            "title": f"Session {i}",
            "message": f"Check item {i} " + ("detail " * 8),
            "status": "done",
            "response": f"Verified {i}",
        }
        for i in range(4)
    ]
    monkeypatch.setattr(messaging, "history", lambda: list(rows))
    messages.open_history()
    page1 = messages.history_lines(painter, cols=60, view=6)
    assert len(page1) == 6
    assert "Message history · newest first" in page1[0]

    messages.navigate("down", page=5)
    messages.navigate("down", page=5)
    assert messages.scroll == 2
    messages.open_history(reset_scroll=False)
    assert messages.scroll == 2
    messages.navigate("r", page=5)
    assert messages.scroll == 0
    messages.navigate("pgdn", page=5)
    assert messages.scroll == 5
    messages.navigate("up", page=5)
    assert messages.scroll == 4
    messages.navigate("M", page=5)
    assert messages.history is None
