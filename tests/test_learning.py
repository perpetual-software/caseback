from __future__ import annotations

import shutil
import sqlite3
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest

from caseback import ask, cli, config, learning, usage
from caseback.agents.antigravity import AntigravityCLI
from caseback.agents.codex import CodexCLI
from caseback.launch import Choice, Launcher
from caseback.model import Activity, LimitWindow, Session, Snapshot, Status, Tokens, UsageLimits
from caseback.route import route
from caseback.ui.live import AskBox, LiveView
from caseback.ui.text import Painter
from caseback.ui.tmux import LAUNCH_OPTION, Tmux
from test_ask import RecordingTmux
from test_live import FakeTmux, press
from test_route import StubAgent, lim

from conftest import NOW


@pytest.fixture(autouse=True)
def private_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setattr(time, "time", lambda: NOW)


def sample(i: int, *, percent: float | None = None) -> Snapshot:
    at = NOW + i * 10
    a = Activity(
        model_id="gpt-6",
        last_prompt_at=at - 7,
        last_response_at=at - 2,
        last_prompt="secret prompt",
        last_response="sensitive reply",
        last_written=at - 2,
        tokens=Tokens(output=i * 130),
    )
    s = Session(
        "codex",
        "Codex",
        "private-session",
        123,
        "/private/work",
        Status.IDLE,
        "",
        True,
        NOW - 100,
        at,
        activity=a,
    )
    w = LimitWindow("week", percent if percent is not None else 10 + i * 2, NOW + 3600)
    return Snapshot(at, [s], [UsageLimits("codex", "Codex", at, (w,), plan="secret plan")])


def test_private_history_turn_estimates_and_totals(capsys: pytest.CaptureFixture[str]) -> None:
    observer = learning.Observer()
    launch = learning.Launch(
        learning.project_id("/private/work"), "code", "codex", "gpt-6", "high", "auto"
    )
    uid = launch.record()
    tags = {"codex:private-session": uid}
    for i in range(4):
        snap = sample(i)
        observer.observe(snap, tags)
        observer.observe(snap, tags)
    limits = sample(3).limits[0]
    hist = observer.history
    est = hist.estimate(limits, "gpt-6", "high", "code", NOW + 30)
    assert est == learning.Estimate(42, "week", 3, 2)
    assert hist.estimate(limits, "gpt-6", "low", "code", NOW + 30) is None
    assert hist.estimate(limits, "gpt-6", "high", "review", NOW + 30) is None
    assert hist.estimate(limits, "gpt-6", "high", "code", NOW + 1000) is None
    assert hist.estimate(replace(limits, plan="other"), "gpt-6", "high", "code", NOW + 30) is None
    report = usage.report(NOW + 40)
    assert report.models == [("codex", "gpt-6", 1, 390)]
    assert report.accepted == 1
    assert sum(report.daily) == 390
    assert "~42 left" in "\n".join(report.lines(sample(3)))
    path = learning.path()
    assert path.stat().st_mode & 0o777 == 0o600
    for secret in (
        b"private-session",
        b"secret prompt",
        b"sensitive reply",
        b"/private/work",
        b"secret plan",
    ):
        assert secret not in path.read_bytes()
    assert cli.main(["usage"]) == 0
    assert "off" in capsys.readouterr().out
    config.config_path().parent.mkdir(parents=True)
    config.config_path().write_text("[routing]\nlearn=true")
    assert cli.main(["usage", "--days", "7"]) == 0
    assert "last 7 days" in capsys.readouterr().out
    assert cli.main(["usage", "--clear"]) == 0
    assert not usage.report(NOW).models
    assert not learning.history(True, NOW).launches


@pytest.mark.parametrize(
    "why",
    ["overlap", "reset", "stale", "unread", "plan", "no end", "model", "decrease", "replaced"],
)
def test_no_learning_from_ambiguous_turns(why: str) -> None:
    before, after = sample(0), sample(1)
    limits = after.limits[0]
    tags: dict[str, str] = {}
    if why == "overlap":
        after.sessions.append(replace(after.sessions[0], session_id="other", status=Status.BUSY))
    elif why == "reset":
        before.limits[0] = replace(before.limits[0], windows=(LimitWindow("week", 75, NOW + 5),))
    elif why == "stale":
        before.limits[0] = replace(before.limits[0], captured_at=NOW - 1000)
    elif why == "unread":
        after.unread = ["codex"]
    elif why == "plan":
        after.limits[0] = replace(limits, plan="new")
    elif why == "no end":
        after.limits[0] = replace(limits, captured_at=NOW + 1)
    elif why == "model":
        tags[after.sessions[0].key] = learning.Launch(
            "hash", "code", "codex", "other", "", "auto"
        ).record()
    elif why == "decrease":
        after = sample(1, percent=4)
    elif why == "replaced":
        after.sessions[0].status = Status.BUSY
    observer = learning.Observer()
    observer.observe(before, tags)
    observer.observe(after, tags)
    if why == "replaced":
        observer.observe(sample(2), tags)
    assert not observer.history.costs
    if why == "reset":
        assert usage.report(NOW + 11).resets == [("codex", "week", 1, 25)]


def test_wait_for_new_report_and_deduplicate_across_dashboards() -> None:
    busy = sample(1)
    busy.sessions[0].status = Status.BUSY
    finished = sample(1)
    finished.taken_at += 1
    finished.limits[0] = sample(0).limits[0]
    busy.limits[0] = sample(0).limits[0]
    for _ in range(2):
        observer = learning.Observer()
        for snap in (sample(0), busy, finished):
            observer.observe(snap, {})
        assert observer.pending != {}
        reported = sample(1)
        reported.taken_at += 3
        observer.observe(reported, {})
        assert list(observer.history.costs.values()) == [[2.0]]
    assert sum(usage.report(NOW + 90).daily) == 130
    assert not learning.history(True, NOW + learning.RETENTION + 100).costs


def test_strategy_choices_and_project_restrictions(tmp_path: Path) -> None:
    cfgpath = tmp_path / "settings"
    cfgpath.write_text(f'''[routing]
strategy="quality"
learn=true
[projects."{tmp_path}"]
prefer="codex"
allow=["codex"]
strategy="reset"
[projects."{tmp_path}/blocked"]
allow="not a list"
''')
    cfg = config.load_config(cfgpath)
    assert len(cfg.warnings) == 1
    assert cfg.learn
    assert cfg.strategy == "quality"
    agents = [StubAgent("claude", "Claude"), StubAgent("codex", "Codex")]
    snap = Snapshot(
        NOW,
        limits=[
            lim("claude", "Claude", 35, resets_in=3600),
            lim("codex", "Codex", 10, resets_in=20000),
        ],
    )

    def pick(strategy: str = "", cwd: str = "/", agent: str = "", source: str = "") -> str:
        d = route(
            agents,
            snap,
            cwd=cwd,
            config=cfg,
            prefer_agent=agent,
            source=source,
            strategy=strategy,
            which=str,
        )
        assert d.to_dict()["strategy"] == (
            strategy or cfg.project(source or cwd).strategy or "quality"
        )
        return d.selected.agent if d.selected else ""

    assert pick() == "claude"
    assert pick("balanced") == "codex"
    assert pick("reset") == "claude"
    assert pick("economy") == "codex"
    assert pick(cwd=str(tmp_path / "repo")) == "codex"
    assert not pick(source=str(tmp_path), agent="claude")
    assert not pick(cwd=str(tmp_path / "blocked"))
    snap.limits[0] = lim("claude", "Claude", 100)
    for strategy in config.STRATEGIES:
        assert pick(strategy) == "codex"


@pytest.mark.parametrize("provider", ["codex", "antigravity"])
def test_default_launch_observations_reach_auto(provider: str, tmp_path: Path) -> None:
    agent = CodexCLI() if provider == "codex" else AntigravityCLI()
    observed = "gpt-6" if provider == "codex" else "gemini-3.1-pro"
    cfg = config.RoutingConfig(learn=True)
    tmux = RecordingTmux()
    result = ask.ask(
        [agent], "test task", cwd=str(tmp_path), cfg=cfg, tmux=tmux, load=Snapshot, which=str
    )
    assert result.status == "launched"
    assert result.model == ""
    uid = next(c[-1] for c in tmux.calls if LAUNCH_OPTION in c)
    observer = learning.Observer()
    for i in range(4):
        snap = sample(i)
        session = snap.sessions[0]
        session.agent = provider
        assert session.activity
        session.activity.model_id = observed
        snap.limits[0] = replace(snap.limits[0], agent=provider)
        observer.observe(snap, {session.key: uid})
    hist = learning.history(True, snap.taken_at)
    decision = route([agent], snap, cwd=str(tmp_path), config=cfg, history=hist, which=str)
    assert decision.selected
    assert decision.selected.estimate == learning.Estimate(42, "week", 3, 2)
    assert hist.estimate(snap.limits[0], observed, "", "default", snap.taken_at) is None
    report = usage.report(snap.taken_at)
    assert report.models == [(provider, observed, 1, 390)]
    assert "default model" in "\n".join(report.lines(snap))


def test_economy_waits_for_comparable_estimates() -> None:
    agents = [StubAgent("claude", "Claude"), StubAgent("codex", "Codex")]
    snap = Snapshot(NOW, limits=[lim("claude", "Claude", 30), lim("codex", "Codex", 45)])
    history = learning.History(
        costs={("codex", "", "", "default", learning.digest(""), "5h"): [1.0] * 12}
    )
    partial = route(
        agents,
        snap,
        cwd="/",
        strategy="economy",
        config=config.RoutingConfig(learn=True),
        history=history,
        which=str,
    )
    assert partial.selected
    assert partial.selected.agent == "claude"
    assert partial.alternatives[0].estimate
    assert partial.alternatives[0].score == 55
    history.costs[("claude", "sonnet", "", "default", learning.digest(""), "5h")] = [14.0] * 12
    for enabled in (False, True):
        d = route(
            agents,
            snap,
            cwd="/",
            strategy="economy",
            config=config.RoutingConfig(learn=enabled),
            history=history,
            which=str,
        )
        assert d.selected
        if enabled:
            assert d.selected.agent == "codex"
            assert d.selected.to_dict()["estimate"]["turns"] == 55
            assert "moderate confidence" in d.reason
        else:
            assert d.selected.agent == "claude"


def test_launch_recorded_only_after_success_and_attached_by_pane(tmp_path: Path) -> None:
    tmux = RecordingTmux()
    for dry in (True, False):
        result = ask.ask(
            [StubAgent("codex", "Codex")],
            "private task",
            cwd=str(tmp_path),
            role="code",
            cfg=config.RoutingConfig(learn=True),
            dry_run=dry,
            tmux=tmux,
            load=Snapshot,
            which=str,
        )
        assert result.exit_code == 0
        assert learning.path().exists() != dry
    tag = next(c[-1] for c in tmux.calls if LAUNCH_OPTION in c)
    hist = learning.history(True, NOW)
    assert hist.launches[tag].role == "code"
    assert b"private task" not in learning.path().read_bytes()
    pane = f"%9\t$1\t@9\t/dev/ttys009\t0\tw\t\tcode\t{tag}"
    view = Tmux(
        run=lambda cmd: pane if cmd[0] == "list-panes" else "",
        ttys=lambda pids: {123: "/dev/ttys009"},
    )
    view.refresh(sample(1).sessions)
    assert view.launches == {"codex:private-session": tag}


def test_suggestions_are_explicit_and_project_scoped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(shutil, "which", str)
    cwd = str(tmp_path)
    (tmp_path / ".git").mkdir()
    project = learning.project_id(cwd)
    assert project == learning.project_id(str(tmp_path / "src"))
    launch = learning.Launch(project, "default", "codex", "gpt-6", "", "manual")
    for _ in range(3):
        launch.record()
    hist = learning.history(True, NOW)
    assert not hist.suggestion(project, "review")
    assert not hist.suggestion("other", "default")
    assert hist.suggestion(project, "default") == ("codex", "gpt-6")
    agents = [StubAgent("claude", "Claude"), StubAgent("codex", "Codex")]
    view = LiveView(
        Snapshot,
        Painter(False),
        interval=2,
        bell=False,
        context_window=0,
        tmux=FakeTmux({}),
        launcher=Launcher(agents, cwd, cwd),
        routing_config=config.RoutingConfig(learn=True),
    )
    view.refresh(NOW)
    press(view, "U")
    assert view.usage
    assert view.usage.days == 30
    press(view, "\t")
    assert view.usage
    assert int(view.usage.days) == 7
    press(view, "\x1b")
    box = AskBox("Auto", cwd, ("default",), prompt="task")
    view.ask_box = box
    assert "Ctrl-Y  try Codex (gpt-6)" in "\n".join(view.ask_lines(box, 110, 20))
    press(view, "\x14")
    assert box.strategy == "quality"
    assert not box.suggested
    press(view, "\x19")
    assert box.suggested == ("codex", "gpt-6")
    press(view, "\r")
    assert view.start_with
    assert view.start_with.launch
    assert view.start_with.launch.kind == "override"
    assert "--model=gpt-6" in view.start_with.command
    view.routing_config = config.RoutingConfig(projects={tmp_path: config.Project(allow=())})
    assert not view._start_options(Choice("", "", cwd, ("claude",), agent="claude"))


def test_disabled_and_demo_do_not_read_personal_statistics() -> None:
    from caseback.demo import usage_report

    view = LiveView(Snapshot, Painter(False), interval=2, bell=False, context_window=0)
    press(view, "U")
    assert view.usage
    assert "off" in " ".join(view.usage.lines())
    assert not learning.path().exists()
    view.usage_report = usage_report
    press(view, "U")
    press(view, "U")
    assert view.usage
    assert "example data" in " ".join(view.usage.lines())
    assert not learning.path().exists()


def test_broken_history_does_not_block_routing(tmp_path: Path) -> None:
    target = learning.path()
    target.parent.mkdir(parents=True)
    target.write_bytes(b"not a database")
    assert learning.history(True, NOW).error
    assert usage.report(NOW).error
    agent = StubAgent("claude", "Claude")
    result = ask.ask(
        [agent],
        "check",
        cwd=str(tmp_path),
        cfg=config.RoutingConfig(learn=True),
        tmux=RecordingTmux(),
        load=Snapshot,
        which=str,
    )
    assert result.status == "launched"


def test_different_dashboard_intervals_do_not_inflate_counts() -> None:
    coarse, fine = learning.Observer(), learning.Observer()
    for observer in (coarse, fine):
        observer.observe(sample(0), {})
    fine.observe(sample(1), {})
    coarse.observe(sample(2), {})
    fine.observe(sample(3), {})
    assert sum(usage.report(NOW + 31).daily) == 390


def test_explicit_agent_and_model_cannot_bypass_project_rule(tmp_path: Path) -> None:
    cfg = config.RoutingConfig(projects={tmp_path: config.Project(allow=("codex",))})
    agents = [StubAgent("claude", "Claude"), StubAgent("codex", "Codex")]
    for agent, model in (("claude", ""), ("", "opus")):
        result = ask.ask(
            agents,
            "task",
            cwd=str(tmp_path),
            cfg=cfg,
            dry_run=True,
            prefer_agent=agent,
            prefer_model=model,
            load=Snapshot,
            which=str,
        )
        assert result.status == "failed"
        assert "disabled for this project" in result.reason
    assert not learning.path().exists()


def test_history_and_reports_read_committed_snapshot_during_write() -> None:
    launch = learning.Launch("project", "code", "codex", "", "", "auto")
    uid = launch.record()
    assert uid
    with learning.database(NOW) as db:
        assert db.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        db.execute("DELETE FROM launches")
        assert learning.history(True, NOW).launches == {uid: launch}
        assert usage.report(NOW).accepted == 1
        with learning.reader() as reader, pytest.raises(sqlite3.OperationalError, match="readonly"):
            reader.execute("DELETE FROM launches")
    assert not learning.history(True, NOW).launches


def test_existing_database_upgrades_and_prunes_only_on_periodic_writes() -> None:
    path = learning.path()
    path.parent.mkdir(parents=True)
    db = sqlite3.connect(path)
    try:
        with db:
            for table, columns in learning.SCHEMA.items():
                db.execute(f"CREATE TABLE {table} ({columns})")
            db.execute(
                "INSERT INTO launches (at,id,project,role,agent,model,effort,kind) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (
                    NOW - learning.RETENTION + 10,
                    "old",
                    "project",
                    "review",
                    "codex",
                    "model",
                    "",
                    "auto",
                ),
            )
    finally:
        db.close()
    assert usage.report(NOW).accepted == 1
    with learning.database(NOW) as db:
        assert db.execute("PRAGMA journal_mode").fetchone() == ("wal",)
    assert not learning.history(True, NOW + 11).launches
    assert not usage.report(NOW + 11).accepted
    with learning.database(NOW + 11) as db:
        assert db.execute("SELECT count(*) FROM launches").fetchone() == (1,)
    with learning.database(NOW + 3600) as db:
        assert db.execute("SELECT count(*) FROM launches").fetchone() == (0,)


def test_streaming_writes_leave_keyboard_loop_free(monkeypatch: pytest.MonkeyPatch) -> None:
    view = LiveView(
        lambda now: sample(int((now - NOW) / 10)),
        Painter(False),
        interval=2,
        bell=False,
        context_window=0,
        routing_config=config.RoutingConfig(learn=True),
    )
    view.refresh(NOW)
    assert view.observer
    observe = view.observer.observe
    started, release = threading.Event(), threading.Event()

    def waiting(snap: Snapshot, tags: dict[str, str]) -> None:
        if threading.current_thread() is not threading.main_thread():
            started.set()
            release.wait(5)
        observe(snap, tags)

    monkeypatch.setattr(view.observer, "observe", waiting)
    try:
        view._start_async_refresh(NOW + 10)
        assert view._fetch_thread
        view._fetch_thread.join(5)
        assert view._consume_async_refresh()
        assert started.wait(2)
        press(view, "?")
        assert view.show_help
    finally:
        release.set()
        view.finish_loading()
    assert sum(usage.report(NOW + 10).daily) == 130


def test_daily_bucket_clamps_rounding_at_left_edge() -> None:
    now = 7.0 * learning.DAY
    with learning.database(now) as db:
        db.execute(
            "INSERT INTO activity (at,session,agent,model,total,delta) VALUES (?,?,?,?,?,?)",
            (1e-15, "sid", "codex", "gpt", 42, 42),
        )
    assert usage.report(now, 7).daily == [42, 0, 0, 0, 0, 0, 0]


@pytest.mark.parametrize(
    ("values", "note"),
    [
        ([1.0, 1.0], "learning"),
        ([0.0, 0.0, 1.0], "too small to estimate"),
        ([0.00001] * 3, "too small to estimate"),
        ([learning.MIN_PERCENT] * 3, "%/turn"),
    ],
)
def test_report_and_router_share_precision_threshold(values: list[float], note: str) -> None:
    snap = sample(0)
    key = ("codex", "", "", "default", learning.digest(snap.limits[0].plan), "week")
    report = usage.Report(7, costs={key: values})
    text = "\n".join(report.lines(snap))
    assert note in text
    assert ("left (" in text) == (note == "%/turn")


def test_usage_warns_about_invalid_project_preferences(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = config.config_path()
    path.parent.mkdir(parents=True)
    path.write_text(f'[projects."{tmp_path}"]\nallow=["codex"]\nprefer="claude"')
    project = config.load_config().project(str(tmp_path))
    assert project.prefer == ""
    assert not project.allows("claude")
    assert cli.main(["usage"]) == 0
    err = capsys.readouterr().err
    assert str(path) in err
    assert "excluded by allow" in err
    path.write_text("[routing")
    assert cli.main(["usage"]) == 0
    assert "valid TOML" in capsys.readouterr().err
