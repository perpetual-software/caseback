from __future__ import annotations

import os
import shutil
from pathlib import Path

import pytest

from caseback import demo
from caseback.collect import gather
from caseback.demo import DemoAgent
from caseback.model import Session, Snapshot
from caseback.ui import live
from caseback.ui.live import LiveView, read_keys
from caseback.ui.text import Painter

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
    from caseback.model import Status

    s = next(s for s in demo.sessions(NOW, "/home/dev", started=NOW) if s.key == key)
    s.status = Status.IDLE
    return s


def test_open_folder_refuses_missing_paths(tmp_path: Path) -> None:
    assert not live.open_folder(str(tmp_path / "missing"))
