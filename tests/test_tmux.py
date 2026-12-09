from __future__ import annotations

import subprocess
from collections.abc import Sequence

import pytest

from caseback.model import Session, Status
from caseback.ui import tmux as tmux_module
from caseback.ui.tmux import Tmux, ttys_of

from conftest import NOW


class FakeServer:
    """Answers tmux commands from a fixed layout and records every call."""

    def __init__(
        self,
        panes: Sequence[str] = (),
        clients: Sequence[str] = (),
        *,
        zoomed: str = "0",
        count: str = "2",
        fail: Sequence[str] = (),
        prefix: str | None = "C-b",
    ) -> None:
        self.panes, self.clients = panes, clients
        self.zoomed, self.count, self.fail, self.prefix = zoomed, count, fail, prefix
        self.calls: list[list[str]] = []

    def __call__(self, args: list[str]) -> str | None:
        self.calls.append(args)
        command = args[0]
        if command in self.fail:
            return None
        if command == "list-panes":
            return "".join(line + "\n" for line in self.panes)
        if command == "list-clients":
            return "".join(line + "\n" for line in self.clients)
        if command == "display-message" and "-p" in args:
            return f"{self.zoomed} {self.count}\n"
        if command == "show-options":
            return None if self.prefix is None else self.prefix + "\n"
        return ""

    def commands(self) -> list[str]:
        return [c[0] for c in self.calls]


def pane(pane_id: str, tty: str, window: str = "@1", session: str = "$0") -> str:
    return f"{pane_id}\t{session}\t{window}\t{tty}"


def session(pid: int, status: Status = Status.IDLE, alive: bool = True) -> Session:
    return Session(
        agent="x", agent_name="X", session_id=f"s{pid}", pid=pid, cwd="/w", status=status,
        raw_status=status.value, alive=alive, started_at=NOW, status_since=NOW,
    )  # fmt: skip


TTYS = {100: "/dev/ttys001", 200: "/dev/ttys002", 300: "/dev/ttys009"}


def make(server: FakeServer, tty: str = "/dev/ttys050") -> Tmux:
    return Tmux(run=server, ttys=lambda pids: {p: TTYS[p] for p in pids if p in TTYS}, tty=tty)


def test_each_sessions_pane_is_found_by_its_terminal() -> None:
    server = FakeServer(
        [pane("%1", "/dev/ttys001"), pane("%2", "/dev/ttys002"), "bogus\t$0\t@1\t/dev/ttys009"],
        ["/dev/ttys050\t%2", "/dev/ttys000\t%1"],
    )
    tmux = make(server)
    sessions = [session(100), session(200), session(300), session(400), session(100, alive=False)]
    tmux.refresh(sessions)
    assert tmux.running
    assert {k: p.id for k, p in tmux.panes.items()} == {"x:s100": "%1", "x:s200": "%2"}
    # caseback's own terminal, attached to tmux, is showing %2; another terminal
    # showing %1 isn't you looking
    assert tmux.viewed == {"x:s200"}
    assert not tmux.inside


def test_inside_tmux_you_look_through_the_client_that_showed_caseback() -> None:
    server = FakeServer(
        [pane("%7", "/dev/ttys050", window="@2"), pane("%1", "/dev/ttys001")],
        ["/dev/ttys090\t%7", "/dev/ttys000\t%1"],
    )
    tmux = make(server)
    tmux.refresh([session(100)])
    assert (tmux.inside, tmux.home, tmux.viewed) == (True, "/dev/ttys090", set())
    server.clients = ["/dev/ttys090\t%1"]  # you went to the session's pane
    tmux.refresh([session(100)])
    assert (tmux.home, tmux.viewed) == ("/dev/ttys090", {"x:s100"})


def test_caseback_in_a_pane_of_its_own_is_inside() -> None:
    tmux = make(FakeServer([pane("%7", "/dev/ttys050")]))
    tmux.refresh([])
    assert tmux.inside


def test_no_server_means_nothing_to_jump_to() -> None:
    tmux = make(FakeServer(fail=["list-panes"]))
    tmux.refresh([session(100)])
    assert (tmux.running, tmux.panes, tmux.viewed) == (False, {}, set())


@pytest.mark.parametrize(
    ("zoomed", "count", "zooms"), [("0", "2", True), ("1", "2", False), ("0", "1", False)]
)
def test_showing_a_pane_fills_its_window(zoomed: str, count: str, zooms: bool) -> None:
    server = FakeServer([pane("%1", "/dev/ttys001")], zoomed=zoomed, count=count)
    tmux = make(server)
    tmux.refresh([session(100)])
    shown = tmux.show("x:s100")
    assert shown is not None
    assert ["select-window", "-t", "%1"] in server.calls
    assert ("resize-pane" in server.commands()) is zooms
    assert tmux.attach(shown) == ["tmux", "attach-session", "-t", "$0"]


def test_a_pane_that_has_gone_is_not_shown() -> None:
    server = FakeServer([pane("%1", "/dev/ttys001")], fail=["select-window"])
    tmux = make(server)
    tmux.refresh([session(100)])
    assert tmux.show("x:s100") is None
    assert tmux.show("x:unknown") is None


def test_inside_tmux_the_client_showing_caseback_is_switched() -> None:
    server = FakeServer(
        [pane("%7", "/dev/ttys050", window="@2"), pane("%1", "/dev/ttys001")],
        ["/dev/ttys080\t%1", "/dev/ttys090\t%7"],
    )
    tmux = make(server)
    tmux.refresh([session(100)])
    assert tmux.switch("x:s100") == "/dev/ttys090"
    assert ["switch-client", "-c", "/dev/ttys090", "-t", "%1"] in server.calls


def test_messages_are_literal_and_clean() -> None:
    server = FakeServer()
    assert make(server).tell("/dev/ttys050", "#(touch x) #[fg=red]\x1b[2J done\x07")
    [call] = server.calls
    assert call[:3] == ["display-message", "-l", "-c"]  # -l: never expanded as a format
    assert call[-1] == "#(touch x) ##[fg=red][2J done"  # styles drawn as text


@pytest.mark.parametrize(("raw", "name"), [("C-a", "Ctrl-a"), ("M-x", "M-x"), (None, "Ctrl-b")])
def test_the_prefix_key_is_named_as_people_write_it(raw: str | None, name: str) -> None:
    assert make(FakeServer(prefix=raw)).prefix() == name


def test_terminals_are_read_from_ps(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        assert args[:5] == ["ps", "-o", "pid=", "-o", "tty="]
        out = "  100 ttys001\n  200 ??\n  300 pts/3\n  bad line\n"
        return subprocess.CompletedProcess(args, 0, stdout=out)

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert ttys_of([100, 200, 300]) == {100: "/dev/ttys001", 300: "/dev/pts/3"}
    assert ttys_of([]) == {}


def test_tests_never_reach_a_real_tmux_server() -> None:
    """conftest points tmux at an empty socket directory."""
    assert tmux_module.run_tmux(["list-sessions"]) is None
