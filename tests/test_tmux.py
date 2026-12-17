from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

import pytest

from caseback import __version__
from caseback.model import Session, Status
from caseback.ui import tmux as tmux_module
from caseback.ui.tmux import BACK_KEY, Tmux, ttys_of

from conftest import NOW, Run, children, pane_format, wait_for


def test_dashboard_and_team_panes_use_the_same_project_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in ("XDG_STATE_HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME"):
        monkeypatch.setenv(name, f"/tmp/test paths/{name}")
    dashboard = tmux_module.passed_env()
    team = tmux_module.start_env(tmux_module.Start("agent", "/", team="a" * 32))
    for name in ("XDG_STATE_HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME"):
        setting = f"{name}={os.environ[name]}"
        assert setting in dashboard
        assert setting in team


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
        bound: Sequence[str] = (),
        sessions: str = "",
        windows: str = "",
        marked: dict[str, str] | None = None,
        outside: bool = False,
        pane_state: str = "0\tzsh",  # a pane's #{pane_dead} and #{pane_start_command}
    ) -> None:
        self.pane_state = pane_state
        self.sessions, self.windows, self.marked = sessions, windows, marked or {}
        self.outside = outside  # caseback brought its terminal into tmux
        self.panes, self.clients = list(panes), list(clients)
        self.zoomed, self.count, self.fail, self.prefix = zoomed, count, fail, prefix
        self.bound = set(bound)  # root-table keys someone has bound
        self.calls: list[list[str]] = []

    def __call__(self, args: list[str]) -> str | None:
        self.calls.append(args)
        command = args[0]
        if command in self.fail:
            return None
        if command == "show-options" and tmux_module.CAME_FROM_OUTSIDE in args:
            return "1\n" if self.outside else ""
        if command == "display-message" and "-p" in args:
            asked_state = "pane_dead" in args[-1]
            return (self.pane_state if asked_state else f"{self.zoomed} {self.count}") + "\n"
        if "-P" in args:  # a new pane, described in the format asked for
            made = {"#{pane_id}": "%9", "#{session_id}": "$7", "#{window_id}": "@9"}
            return "\t".join(made[f] for f in args[args.index("-F") + 1].split("\t")) + "\n"
        if command == "list-panes" and "-s" in args:  # marked: caseback runs there
            ids = [p.split("\t")[0] for p in self.panes]
            return "".join(f"{self.marked.get(i, '')}\t{i}\n" for i in ids)
        answers = {
            "list-panes": "".join(line + "\n" for line in self.panes),
            "list-clients": "".join(line + "\n" for line in self.clients),
            "list-keys": f"bind-key -T root {args[-1]} x\n" if args[-1] in self.bound else None,
            "show-options": None if self.prefix is None else self.prefix + "\n",
            "list-sessions": self.sessions,
            "list-windows": self.windows,
        }
        return answers.get(command, "")

    def commands(self) -> list[str]:
        return [c[0] for c in self.calls]


def pane(
    pane_id: str, tty: str, window: str = "@1", *, zoomed: bool = False, name: str = "w"
) -> str:
    return f"{pane_id}\t$0\t{window}\t{tty}\t{int(zoomed)}\t{name}"


def session(pid: int, status: Status = Status.IDLE, alive: bool = True) -> Session:
    return Session(
        agent="x", agent_name="X", session_id=f"s{pid}", pid=pid, cwd="/w", status=status,
        raw_status=status.value, alive=alive, started_at=NOW, status_since=NOW,
    )  # fmt: skip


TTYS = {100: "/dev/ttys001", 200: "/dev/ttys002", 300: "/dev/ttys009"}
YOU = "/dev/ttys050"  # caseback's own terminal
SESSIONS = [session(100), session(200)]


def make(server: FakeServer, tty: str = YOU) -> Tmux:
    return Tmux(run=server, ttys=lambda pids: {p: TTYS[p] for p in pids if p in TTYS}, tty=tty)


# ── finding panes ───────────────────────────────────────────────────────────
def test_each_sessions_pane_is_found_by_its_terminal() -> None:
    server = FakeServer(
        [pane("%1", "/dev/ttys001"), pane("%2", "/dev/ttys002", "@2"), "bogus\t$0\t@1\t/dev/x\t0"],
        [f"{YOU}\t%2", "/dev/ttys000\t%1"],
    )
    tmux = make(server)
    tmux.refresh([*SESSIONS, session(300), session(400), session(100, alive=False)])
    assert tmux.running
    assert {k: p.id for k, p in tmux.panes.items()} == {"x:s100": "%1", "x:s200": "%2"}
    # outside tmux, your terminal shows %2 while you're in it; another terminal
    # showing %1 isn't you looking
    assert tmux.viewed == {"x:s200"}
    assert not tmux.inside


@pytest.mark.parametrize(("zoomed", "seen"), [(False, {"%1", "%4"}), (True, {"%1"})])
def test_a_zoomed_window_shows_one_pane(zoomed: bool, seen: set[str]) -> None:
    server = FakeServer(
        [pane("%1", "/dev/ttys001", zoomed=zoomed), pane("%4", "/dev/ttys004", zoomed=zoomed)],
        [f"{YOU}\t%1"],
    )
    tmux = make(server)
    tmux.refresh([])
    assert tmux.on_screen(YOU) == seen
    assert tmux.on_screen(None) == set()


def test_no_server_means_nothing_to_jump_to() -> None:
    tmux = make(FakeServer(fail=["list-panes"]))
    tmux.refresh(SESSIONS)
    assert (tmux.running, tmux.panes, tmux.viewed) == (False, {}, set())


# ── outside tmux: zoom and attach ───────────────────────────────────────────
@pytest.mark.parametrize(
    ("zoomed", "count", "zooms"), [("0", "2", True), ("1", "2", False), ("0", "1", False)]
)
def test_showing_a_pane_fills_its_window(zoomed: str, count: str, zooms: bool) -> None:
    server = FakeServer([pane("%1", "/dev/ttys001")], zoomed=zoomed, count=count)
    tmux = make(server)
    tmux.refresh(SESSIONS)
    shown = tmux.show("x:s100")
    assert shown is not None
    assert ["select-window", "-t", "%1"] in server.calls
    assert ("resize-pane" in server.commands()) is zooms
    assert tmux.attach(shown) == ["tmux", "attach-session", "-t", "$0"]


def test_a_pane_that_has_gone_is_not_shown() -> None:
    server = FakeServer([pane("%1", "/dev/ttys001")], fail=["select-window"])
    tmux = make(server)
    tmux.refresh(SESSIONS)
    assert tmux.show("x:s100") is None
    assert tmux.show("x:unknown") is None


# ── inside tmux: beside caseback ────────────────────────────────────────────
def inside() -> tuple[FakeServer, Tmux]:
    server = FakeServer(
        [pane("%7", YOU, "@9"), pane("%1", "/dev/ttys001", "@1"), pane("%2", "/dev/ttys002", "@2")],
        ["/dev/ttys090\t%7", "/dev/ttys000\t%1"],
    )
    tmux = make(server)
    tmux.refresh(SESSIONS)
    return server, tmux


def test_inside_tmux_you_use_the_client_showing_caseback() -> None:
    _, tmux = inside()
    assert (tmux.inside, tmux.home, tmux.viewed) == (True, "/dev/ttys090", set())
    assert tmux.caseback_on_screen


def test_the_first_jump_moves_the_pane_beside_caseback() -> None:
    server, tmux = inside()
    assert tmux.beside("x:s100") == "/dev/ttys090"
    assert ["join-pane", "-h", "-l", "50%", "-s", "%1", "-t", "%7"] in server.calls
    assert server.calls[-1] == ["select-pane", "-t", "%1"]
    assert tmux.staged == "%1"

    # tmux now has %1 beside caseback, and you are in it: you're looking at it, and
    # caseback is still on screen next to it
    server.panes = [pane("%7", YOU, "@9"), pane("%1", "/dev/ttys001", "@9"),
                    pane("%2", "/dev/ttys002", "@2")]  # fmt: skip
    server.clients = ["/dev/ttys090\t%1"]
    tmux.refresh(SESSIONS)
    assert (tmux.home, tmux.staged, tmux.viewed) == ("/dev/ttys090", "%1", {"x:s100"})
    assert tmux.caseback_on_screen

    # the next jump swaps the other session in, sending %1 back where %2 was
    assert tmux.beside("x:s200") == "/dev/ttys090"
    assert ["swap-pane", "-s", "%2", "-t", "%1"] in server.calls
    assert tmux.staged == "%2"


def test_a_session_already_beside_caseback_is_only_selected() -> None:
    server, tmux = inside()
    server.panes.append(pane("%3", "/dev/ttys009", "@9"))
    tmux.refresh([session(300)])
    assert tmux.beside("x:s300") == "/dev/ttys090"
    assert "join-pane" not in server.commands()
    assert server.calls[-1] == ["select-pane", "-t", "%3"]


def test_a_zoomed_caseback_is_unzoomed_to_make_room() -> None:
    server = FakeServer(
        [pane("%7", YOU, "@9", zoomed=True), pane("%1", "/dev/ttys001")], ["/dev/ttys090\t%7"]
    )
    tmux = make(server)
    tmux.refresh(SESSIONS)
    tmux.beside("x:s100")
    assert ["resize-pane", "-Z", "-t", "%7"] in server.calls


def test_no_jump_without_your_client_or_if_tmux_refuses() -> None:
    server, tmux = inside()
    tmux.home = None
    assert tmux.beside("x:s100") is None
    server, tmux = inside()
    server.fail = ["join-pane"]
    assert tmux.beside("x:s100") is None
    assert tmux.staged is None


# ── the way back ────────────────────────────────────────────────────────────
def bind_calls(server: FakeServer) -> list[list[str]]:
    return [c for c in server.calls if c[0] == "bind-key"]


def test_ctrl_backslash_takes_only_you_back() -> None:
    server, tmux = inside()
    assert tmux.bind_back("/dev/ttys090")
    [bind] = bind_calls(server)
    assert bind == [
        "bind-key", "-T", "root", BACK_KEY, "if-shell", "-F", "#{==:#{client_tty},/dev/ttys090}",
        'if-shell -F "#{==:#{pane_id},%7}" "resize-pane -Z -t %7"'  # you, on caseback: widen
        ' "switch-client -t %7 ; select-pane -t %7"',  # you, in a session: back to caseback
        "send-keys -H 1c",  # anyone else: the key as usual
    ]  # fmt: skip
    tmux.unbind_back()
    assert server.calls[-1] == ["unbind-key", "-T", "root", BACK_KEY]
    tmux.unbind_back()  # only once
    assert server.commands().count("unbind-key") == 1


def test_from_outside_tmux_ctrl_backslash_detaches() -> None:
    server = FakeServer([pane("%1", "/dev/ttys001")])
    tmux = make(server)
    tmux.refresh(SESSIONS)
    assert tmux.bind_back(YOU)
    assert bind_calls(server)[0][-2] == "detach-client"


def test_your_own_ctrl_backslash_binding_is_left_alone() -> None:
    server, tmux = inside()
    server.bound.add(BACK_KEY)
    assert not tmux.bind_back("/dev/ttys090")
    assert bind_calls(server) == []
    tmux.unbind_back()
    assert "unbind-key" not in server.commands()
    assert not tmux.bind_back("not a tty")


# ── messages ────────────────────────────────────────────────────────────────
def test_messages_are_literal_and_clean() -> None:
    server = FakeServer()
    assert make(server).tell(YOU, "#(touch x) #[fg=red]\x1b[2J done\x07")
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


# ── opening in tmux ─────────────────────────────────────────────────────────
class Exec:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def __call__(self, file: str, args: list[str]) -> None:
        self.calls.append(args)


LAST_USED = "100\t$0\n300\t$4\n"  # last attached, session id


@pytest.fixture
def tmux_installed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/tmux")


def test_caseback_opens_in_a_window_of_its_own_in_your_latest_session(
    tmux_installed: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.setenv("CUSTOM_AGENT_HOME", "/tmp/custom")
    server, exec_ = FakeServer(sessions=LAST_USED), Exec()
    assert tmux_module.move_into_tmux(
        ["-i", "1"], run=server, exec_=exec_, extra_env=("CUSTOM_AGENT_HOME",)
    )
    [new] = [c for c in server.calls if c[0] == "new-window"]
    assert new[:5] == ["new-window", "-t", "$4:", "-n", "caseback"]  # the session used last
    *options, python, m, caseback, i, one = new[new.index("#{pane_id}") + 1 :]
    assert [python, m, caseback, i, one] == [sys.executable, "-m", "caseback", "-i", "1"]
    pairs = list(zip(options[0::2], options[1::2], strict=True))
    assert ("-e", "NO_COLOR=1") in pairs
    assert ("-e", "CUSTOM_AGENT_HOME=/tmp/custom") in pairs
    assert "split-window" not in server.commands()  # nothing to start beside it
    assert exec_.calls == [["tmux", "attach-session", "-t", "$4"]]
    # so that quitting takes this terminal back out of tmux
    assert ["set-option", "-p", "-t", "%9", "@caseback-outside", "1"] in server.calls


def test_the_window_caseback_is_running_in_is_reused(tmux_installed: None) -> None:
    server = FakeServer(
        [pane("%5", "/dev/ttys005", "@5"), pane("%6", "/dev/ttys006", "@5")],
        sessions=LAST_USED, marked={"%6": __version__},
    )  # fmt: skip
    exec_ = Exec()
    assert tmux_module.move_into_tmux([], run=server, exec_=exec_, beside=START)
    assert ["select-window", "-t", "%6"] in server.calls
    assert "new-window" not in server.commands()
    assert "respawn-pane" not in server.commands()  # the same version: left running
    [split] = [c for c in server.calls if c[0] == "split-window"]
    assert split[5] == "%6"


def test_a_window_left_behind_by_caseback_is_not_reused(tmux_installed: None) -> None:
    server = FakeServer([pane("%5", "/dev/ttys005", "@5", name="caseback")], sessions=LAST_USED)
    assert tmux_module.move_into_tmux([], run=server, exec_=Exec())
    assert "new-window" in server.commands()


START = tmux_module.Start("'/bin/claude' || wait", "/work", ("CLAUDE_CONFIG_DIR",))


def test_starting_a_session_from_outside_tmux_puts_it_beside_caseback(
    tmux_installed: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "/tmp/claude")
    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.setenv("PATH", "/opt/node/bin:/usr/bin:/bin")
    server, exec_ = FakeServer(sessions=LAST_USED), Exec()
    assert tmux_module.move_into_tmux([], run=server, exec_=exec_, beside=START)
    [split] = [c for c in server.calls if c[0] == "split-window"]
    assert split[:9] == ["split-window", "-h", "-l", "50%", "-t", "%9", "-c", "/work", "-e"]
    # its own and your PATH (a server started elsewhere has its own), not NO_COLOR
    assert split[9:] == ["PATH=/opt/node/bin:/usr/bin:/bin", "-e", "CLAUDE_CONFIG_DIR=/tmp/claude",
                         "sh", "-c", START.line]  # fmt: skip
    assert exec_.calls == [["tmux", "attach-session", "-t", "$4"]]


def test_with_no_tmux_running_starting_a_session_starts_tmux(tmux_installed: None) -> None:
    server, exec_ = FakeServer(), Exec()  # no sessions
    assert tmux_module.move_into_tmux([], run=server, exec_=exec_, beside=START)
    assert server.commands()[-3:] == ["new-session", "set-option", "split-window"]
    assert exec_.calls == [["tmux", "attach-session", "-t", "$7"]]


def test_without_tmux_caseback_stays_where_it_is(monkeypatch: pytest.MonkeyPatch) -> None:
    exec_ = Exec()
    monkeypatch.setattr(shutil, "which", lambda name: None)
    assert not tmux_module.move_into_tmux([], run=FakeServer(sessions=LAST_USED), exec_=exec_)
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/tmux")
    assert not tmux_module.move_into_tmux([], run=FakeServer(), exec_=exec_)  # no server
    failing = FakeServer(sessions=LAST_USED, fail=["new-window"])
    assert not tmux_module.move_into_tmux([], run=failing, exec_=exec_)
    assert exec_.calls == []


def test_caseback_marks_its_pane_and_adopts_the_one_beside_it() -> None:
    server = FakeServer([
        pane("%7", YOU, "@2", name="caseback"), pane("%1", "/dev/ttys001", "@2", name="caseback"),
    ])  # fmt: skip
    tmux = make(server)
    tmux.refresh(SESSIONS)
    tmux.refresh(SESSIONS)
    marks = [c for c in server.calls if c[0] == "set-option"]
    assert marks == [["set-option", "-p", "-t", "%7", "@caseback", __version__]]  # once
    assert tmux.staged == "%1"


def test_in_a_window_of_yours_no_pane_is_taken_for_the_one_beside() -> None:
    server = FakeServer([pane("%7", YOU, "@2"), pane("%1", "/dev/ttys001", "@2")])
    tmux = make(server)
    tmux.refresh(SESSIONS)
    assert tmux.staged is None


def test_on_quit_the_window_is_handed_back_to_its_session() -> None:
    server = FakeServer([
        pane("%7", YOU, "@2", name="caseback"), pane("%1", "/dev/ttys001", "@2", name="caseback"),
    ])  # fmt: skip
    tmux = make(server)
    tmux.refresh(SESSIONS)
    tmux.leave()
    assert server.calls[-1] == ["rename-window", "-t", "@2", "s100"]  # its session's name


def test_quitting_takes_you_back_out_of_tmux_if_caseback_brought_you_in() -> None:
    for outside, detached in ((True, True), (False, False)):
        server = FakeServer(
            [pane("%7", YOU, "@2", name="caseback")], ["/dev/ttys090\t%7"], outside=outside
        )
        tmux = make(server)
        tmux.refresh(SESSIONS)
        tmux.leave()
        assert (["detach-client", "-t", "/dev/ttys090"] in server.calls) is detached


def test_quitting_leaves_you_in_tmux_if_you_are_looking_elsewhere() -> None:
    server = FakeServer(
        [pane("%7", YOU, "@2", name="caseback"), pane("%1", "/dev/ttys001", "@3")],
        ["/dev/ttys090\t%1"],  # your terminal is on a session, not on caseback
        outside=True,
    )
    tmux = make(server)
    tmux.refresh(SESSIONS)
    tmux.leave()
    assert "detach-client" not in server.commands()


def test_on_quit_a_window_with_no_known_session_names_itself() -> None:
    server = FakeServer([
        pane("%7", YOU, "@2", name="caseback"), pane("%1", "/dev/ttys077", "@2", name="caseback"),
    ])  # fmt: skip
    tmux = make(server)
    tmux.refresh(SESSIONS)
    tmux.leave()
    assert server.calls[-1] == ["set-option", "-w", "-t", "@2", "automatic-rename", "on"]


def test_a_session_moved_to_a_window_of_its_own_names_it() -> None:
    server = FakeServer([
        pane("%7", YOU, "@2", name="caseback"), pane("%1", "/dev/ttys001", "@2", name="caseback"),
    ], clients=["/dev/ttys090\t%7"])  # fmt: skip
    tmux = make(server)
    tmux.refresh(SESSIONS)
    start = tmux_module.Start("x", "/w")
    assert tmux.start_beside(start) == "/dev/ttys090"
    assert ["break-pane", "-d", "-s", "%1", "-n", "s100"] in server.calls


def test_a_swap_into_a_lone_window_renames_it_after_its_new_session() -> None:
    server = FakeServer([
        pane("%7", YOU, "@2", name="caseback"), pane("%1", "/dev/ttys001", "@2", name="caseback"),
        pane("%2", "/dev/ttys002", "@4", name="s200"),
    ], clients=["/dev/ttys090\t%7"])  # fmt: skip
    tmux = make(server)
    tmux.refresh(SESSIONS)
    assert tmux.beside("x:s200") == "/dev/ttys090"
    assert ["swap-pane", "-s", "%2", "-t", "%1"] in server.calls
    assert ["rename-window", "-t", "@4", "s100"] in server.calls


def test_your_own_back_key_is_looked_up_once() -> None:
    server = FakeServer(bound=[BACK_KEY])
    tmux = make(server)
    assert not tmux.bind_back(YOU)
    assert not tmux.bind_back(YOU)
    assert server.commands().count("list-keys") == 1


def test_an_older_caseback_is_restarted_as_this_one_in_place(tmux_installed: None) -> None:
    server = FakeServer(
        [pane("%6", "/dev/ttys006", "@5")], sessions=LAST_USED, marked={"%6": "0.1"}
    )
    exec_ = Exec()
    assert tmux_module.move_into_tmux(["-i", "1"], run=server, exec_=exec_)
    [respawn] = [c for c in server.calls if c[0] == "respawn-pane"]
    assert respawn[:4] == ["respawn-pane", "-k", "-t", "%6"]
    assert respawn[-5:] == [sys.executable, "-m", "caseback", "-i", "1"]
    assert exec_.calls == [["tmux", "attach-session", "-t", "$4"]]


# ── restarting a session in its pane, on a real (throwaway) tmux server ────────
def _new_pane(run: Run, line: str) -> str:
    made = run(["new-session", "-d", "-P", "-F", "#{pane_id}", "sh", "-c", line])
    assert made is not None
    return made.strip()


NEW_TEST_LINE = "sleep 41"


def test_a_restarted_sessions_pane_runs_it_again_in_place(real_tmux: Run) -> None:
    run = real_tmux
    pane = _new_pane(run, tmux_module.shell_line(["sleep", "40"]) or "")
    tmux = Tmux(run=run)
    assert tmux.keep_open(pane, keep=True)
    shell = pane_format(run, pane, "#{pane_pid}")
    assert wait_for(lambda: bool(children(shell)))
    for child in children(shell):  # the session, ended as X ends it
        os.kill(child, signal.SIGTERM)
    assert wait_for(lambda: pane_format(run, pane, "#{pane_dead}") == "1")  # kept, not closed
    assert tmux.restart_in(pane, tmux_module.Start(NEW_TEST_LINE, "/"))
    assert pane_format(run, pane, "#{pane_dead}") == "0"
    assert NEW_TEST_LINE in pane_format(run, pane, "#{pane_start_command}")


def test_a_pane_left_waiting_by_an_older_caseback_is_reused(real_tmux: Run) -> None:
    run = real_tmux
    old = f"sleep 40 || {{ echo; echo {tmux_module.FAILED}; read _; }}"  # caseback 0.4
    pane = _new_pane(run, old)
    tmux = Tmux(run=run)
    shell = pane_format(run, pane, "#{pane_pid}")
    assert wait_for(lambda: bool(children(shell)))
    for child in children(shell):  # the session ends; its wrapper waits for Enter
        os.kill(child, signal.SIGTERM)
    assert wait_for(lambda: not children(shell))
    assert tmux.restart_in(pane, tmux_module.Start(NEW_TEST_LINE, "/"))
    assert wait_for(lambda: NEW_TEST_LINE in pane_format(run, pane, "#{pane_start_command}"))


def test_a_pane_running_your_own_shell_is_never_taken_over(real_tmux: Run) -> None:
    run = real_tmux
    pane = _new_pane(run, "sleep 40")  # not caseback's: the session ended, your shell is left
    tmux = Tmux(run=run)
    assert not tmux.restart_in(pane, tmux_module.Start(NEW_TEST_LINE, "/"))
    assert "sleep 40" in pane_format(run, pane, "#{pane_start_command}")  # as it was
    assert not tmux.restart_in("%999", tmux_module.Start(NEW_TEST_LINE, "/"))  # gone


def test_a_restart_that_cant_reuse_the_pane_opens_a_window_without_switching(
    real_tmux: Run,
) -> None:
    run = real_tmux
    pane = _new_pane(run, "sleep 40")
    tmux = Tmux(run=run)
    tmux.refresh([])
    assert tmux.start_hidden(tmux_module.Start(NEW_TEST_LINE, "/"), near=pane)
    windows = run(["list-windows", "-a", "-F", "#{window_active} #{pane_start_command}"]) or ""
    [made] = [w for w in windows.splitlines() if NEW_TEST_LINE in w]
    assert made.startswith("0 ")  # made, but not switched to


def test_move_into_tmux_tags_beside_pane_with_parent_and_role(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("caseback.ui.tmux.shutil.which", lambda _b: "/usr/bin/tmux")
    calls: list[list[str]] = []

    def fake_run(args: list[str]) -> str | None:
        calls.append(args)
        if args[0] == "list-sessions":
            return "100\t$1\n"
        if args[0] == "list-panes":
            return ""
        if args[0] == "new-window":
            return "%5\n"
        if args[0] == "split-window":
            return "%6\n"
        return ""

    beside = tmux_module.Start("echo hi", "/tmp", parent="claude:abc-1", role="review")
    ok = tmux_module.move_into_tmux([], run=fake_run, exec_=lambda _cmd, _args: None, beside=beside)
    assert ok is True
    assert ["set-option", "-p", "-t", "%6", tmux_module.PARENT_OPTION, "claude:abc-1"] in calls
    assert ["set-option", "-p", "-t", "%6", tmux_module.ROLE_OPTION, "review"] in calls


def test_large_argument_is_staged_and_read_back_intact(isolated_cache: Path) -> None:
    prompt = "review this:\n" + "x" * (tmux_module.INLINE_CMD_LIMIT * 2) + "\n\n"
    line = tmux_module._command_line("/bin/echo", ["-n", prompt])
    assert prompt not in line  # passed through a file, not the tmux command
    out = subprocess.run(["sh", "-c", line], capture_output=True, text=True, check=True)
    assert out.stdout == prompt  # trailing newlines kept
    assert list(isolated_cache.glob("**/arg-*")) == []  # removed once read
    [folder] = isolated_cache.glob("**/ask")
    assert folder.stat().st_mode & 0o777 == 0o700  # no one else can list what's in it


def test_staging_sweeps_unread_arguments_left_by_panes_that_never_started(
    tmp_path: Path,
) -> None:
    folder = tmp_path / "ask"
    folder.mkdir()
    stale, fresh = folder / "arg-1-old", folder / "arg-1-new"
    stale.write_text("old")
    fresh.write_text("new")
    hour_ago = NOW - tmux_module.STAGED_MAX_AGE - 1
    os.utime(stale, (hour_ago, hour_ago))
    os.utime(fresh, (NOW, NOW))
    tmux_module._sweep_staged(folder, NOW)
    assert (stale.exists(), fresh.exists()) == (False, True)


def test_a_folder_with_a_hash_in_its_name_is_started_in_as_itself(
    real_tmux: Run, tmp_path: Path
) -> None:
    run = real_tmux
    folder = tmp_path / "notes#Work"  # `#W` would expand to the window's name
    folder.mkdir()
    _new_pane(run, "sleep 40")
    tmux = Tmux(run=run)
    pane = tmux.start_hidden_pane(tmux_module.Start("sleep 40", str(folder)))
    assert pane is not None

    # on Linux tmux reads it from the pane's process, which may not have started yet: until
    # then it says tmux's own folder
    def where() -> Path:
        return Path(pane_format(run, pane.id, "#{pane_current_path}")).resolve()

    wait_for(lambda: where() == folder.resolve())
    assert where() == folder.resolve()


# ── typing into a pane (caseback send), on a real (throwaway) tmux server ──────
PROMPT_SCRIPT = r"""
import os, sys, termios, tty
out = sys.argv[1]
fd = sys.stdin.fileno()
tty.setraw(fd)
os.write(1, b"\x1b[?2004h> ")  # as an agent at its prompt: pastes come bracketed
got, pasting = b"", False
while True:
    got += os.read(fd, 4096)
    pasting = got.rfind(b"\x1b[200~") > got.rfind(b"\x1b[201~")
    if not pasting and got.endswith(b"\r"):
        break
with open(out, "wb") as f:
    f.write(got)
"""


def test_a_paste_arrives_as_one_piece_and_enter_sends_it(real_tmux: Run, tmp_path: Path) -> None:
    run = real_tmux
    script, out = tmp_path / "prompt.py", tmp_path / "got"
    script.write_text(PROMPT_SCRIPT)
    pane = _new_pane(run, f"{sys.executable} {script} {out}")

    def feed(args: list[str], text: str) -> bool:
        return tmux_module.feed_tmux(["-L", "restart-test", "-f", "/dev/null", *args], text)

    tmux = Tmux(run=run, feed=feed)
    assert wait_for(lambda: tmux.before_cursor(pane) == ">")  # tmux drops trailing spaces
    state = tmux.pane_state(pane)
    assert state is not None
    assert (state.dead, state.in_mode, state.input_off) == (False, False, False)
    assert state.bracketed_paste is not False  # None: a tmux before 3.7 can't say
    assert state.tty.startswith("/dev/")
    assert tmux.paste(pane, "[caseback message abc123 from a terminal]\n\nline one\nline two")
    assert tmux.press_enter(pane)
    assert wait_for(out.exists)
    assert out.read_bytes() == (
        b"\x1b[200~[caseback message abc123 from a terminal]\r\rline one\rline two\x1b[201~\r"
    )
    assert "caseback-send" not in (run(["list-buffers"]) or "")  # its buffer is deleted


def test_a_pane_that_isnt_there_takes_nothing(real_tmux: Run) -> None:
    run = real_tmux
    _new_pane(run, "sleep 30")
    tmux = Tmux(run=run, feed=lambda args, text: False)
    assert tmux.pane_state("%99") is None
    assert tmux.before_cursor("%99") is None
    assert not tmux.paste("%0", "x")  # its buffer couldn't be loaded
    assert not tmux.paste("not-a-pane", "x")
    assert not tmux.press_enter("not-a-pane")


def test_what_is_left_of_the_cursor_counts_wide_characters() -> None:
    server = FakeServer()
    tmux = make(server)
    server.calls.clear()

    def answer(args: list[str]) -> str | None:
        server.calls.append(args)
        if args[0] == "display-message":
            return "1\t6\t3\n"  # the cursor after "> 日本": 2 + 2 + 2 cells
        return "> 日本語です\n"

    tmux.run = answer
    assert tmux.before_cursor("%1") == "> 日本"
    assert server.calls[1] == ["capture-pane", "-p", "-t", "%1", "-S", "3", "-E", "3"]
    tmux.run = lambda args: "0\t2\t3\n"  # the cursor hidden: nothing can be told
    assert tmux.before_cursor("%1") is None


def test_a_key_pressed_lately_in_a_terminal_showing_the_pane_is_typing() -> None:
    server = FakeServer(clients=["%1\t1000", "%2\t5000"])
    tmux = make(server)
    assert tmux.typed_in_since("%1", 900)
    assert not tmux.typed_in_since("%1", 1001)
    assert tmux.typed_in_since("%2", 5000)
    assert not tmux.typed_in_since("%3", 0)
