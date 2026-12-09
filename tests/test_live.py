from __future__ import annotations

import os
import shutil
import subprocess
from collections.abc import Collection
from pathlib import Path

import pytest

from caseback import demo
from caseback.collect import gather
from caseback.demo import DemoAgent
from caseback.model import Session, Snapshot, Status
from caseback.ui import live
from caseback.ui.live import LiveView, read_keys
from caseback.ui.text import Painter, width
from caseback.ui.tmux import Pane, Tmux

from conftest import NOW


def make_view(bell: bool = False) -> LiveView:
    agent = DemoAgent(home="/home/dev", started=NOW)
    return LiveView(
        lambda now: gather([agent], now), Painter(color=False),
        interval=2, bell=bell, context_window=0,
    )  # fmt: skip


@pytest.fixture
def terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        shutil, "get_terminal_size", lambda fallback=(0, 0): os.terminal_size((100, 30))
    )


def test_keys_from_raw_input() -> None:
    r, w = os.pipe()
    os.write(w, b"jk\x1b[A\x1b[B\x1b[5~\x1b[6~\x1b[Hq")
    assert read_keys(r) == ["j", "k", "up", "down", "pgup", "pgdn", "home", "q"]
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
    assert view.scroll == page
    assert view.handle("pgup", frame, page)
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
    assert where(view) == (None, None)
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
    assert tmux.told() == ["caseback: Ctrl-\\ or a click on caseback comes back"]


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
