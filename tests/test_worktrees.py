from __future__ import annotations

import json
import shlex
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from caseback import ask, cli, worktrees
from caseback.launch import Launcher
from caseback.model import Snapshot
from caseback.ui.tmux import Pane, Tmux, start_dir
from test_ask import FakeAgent, RecordingTmux
from test_live import FakeTmux, make_view, press

from conftest import Run, wait_for


def git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    if shutil.which("git") is None:
        pytest.skip("git not installed")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    repo = tmp_path / "team's repo #1"
    (repo / "src").mkdir(parents=True)
    git(repo, "init", "-q")
    git(repo, "config", "user.name", "Dev")
    git(repo, "config", "user.email", "dev@example.invalid")
    (repo / "src/a.txt").write_text("committed")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "first")
    return repo


def test_concurrent_checkouts_pin_head_and_preserve_the_source(repo: Path) -> None:
    trees = [worktrees.plan(str(repo / "src")) for _ in range(2)]
    git(repo, "commit", "--allow-empty", "-qm", "later")
    (repo / "src/a.txt").write_text("staged")
    git(repo, "add", ".")
    (repo / "src/a.txt").write_text("unsaved")
    (repo / "new").touch()
    before = git(repo, "status", "--porcelain", "--branch")
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda t: t.create(), trees))
    assert trees[0].path != trees[1].path
    assert trees[0].branch != trees[1].branch
    for tree in trees:
        assert tree.path.parent == repo.parent
        assert git(tree.path, "branch", "--show-current") == tree.branch
        assert git(tree.path, "rev-parse", "HEAD") == git(repo, "rev-parse", "HEAD^")
        assert not git(tree.path, "status", "--porcelain")
        assert not (tree.path / "new").exists()
        assert (tree.cwd / "a.txt").read_text() == "committed"
        (tree.cwd / "a.txt").write_text("agent")
    assert git(repo, "status", "--porcelain", "--branch") == before
    assert (repo / "src/a.txt").read_text() == "unsaved"
    assert git(repo, "show", ":src/a.txt") == "staged"


def test_linked_checkout_waits_for_the_same_registration_lock(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = worktrees.plan(str(repo))
    first.create()
    second = worktrees.plan(str(first.path))
    with worktrees._registration_lock(repo), monkeypatch.context() as patch:
        times = iter((0.0, 61.0))
        patch.setattr(worktrees, "monotonic", lambda: next(times))
        with pytest.raises(worktrees.WorktreeError, match="timed out waiting"):
            second.create()
    assert not second.path.exists()
    second.create()
    assert git(second.path, "rev-parse", "HEAD") == first.commit


def test_worktree_creation_skips_hooks_filters_and_inherited_git_paths(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (repo / ".gitattributes").write_text("*.txt filter=custom\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "attributes")
    marker = repo.parent / "ran"
    command = f"touch {shlex.quote(str(marker))}"
    for hook in ("post-checkout", "reference-transaction", "post-index-change"):
        path = repo / ".git/hooks" / hook
        path.write_text("#!/bin/sh\n" + command + "\n")
        path.chmod(0o700)
    git(repo, "config", "filter.custom.smudge", command + "; cat")
    git(repo, "config", "filter.custom.required", "true")
    monkeypatch.setenv("GIT_DIR", str(repo.parent / "elsewhere"))
    monkeypatch.setenv("GIT_INDEX_FILE", str(repo.parent / "index"))
    tree = worktrees.plan(str(repo))
    tree.create()
    assert (tree.path / "src/a.txt").read_text() == "committed"
    assert not marker.exists()
    assert not (repo.parent / "index").exists()
    out = subprocess.check_output(
        ["sh", "-c", tree.guard("git rev-parse --show-toplevel")], text=True
    )
    assert out.strip() == str(tree.path)


def test_missing_uncommitted_folder_and_occupied_destination(repo: Path) -> None:
    (repo / "scratch").mkdir()
    with pytest.raises(worktrees.WorktreeError, match="not a tracked folder"):
        worktrees.plan(str(repo / "scratch"))
    tree = worktrees.plan(str(repo))
    tree.path.mkdir()
    with pytest.raises(worktrees.WorktreeError, match="cannot create"):
        tree.create()
    assert tree.path.is_dir()
    assert not git(repo, "branch", "--list", "caseback/*")


def test_worktree_without_a_commit_never_starts_in_the_original_folder(repo: Path) -> None:
    empty = repo.parent / "empty"
    empty.mkdir()
    git(empty, "init", "-q")
    tmux = RecordingTmux()
    result = ask.ask(
        [FakeAgent("codex", "Codex")],
        "task",
        cwd=str(empty),
        worktree=True,
        tmux=tmux,
        which=lambda b: f"/bin/{b}",
    )
    assert result.exit_code == 1
    assert "worktree" in result.reason
    assert not tmux.calls


def test_dry_run_reports_the_plan_and_never_writes(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    agent = FakeAgent("codex", "Codex")
    monkeypatch.setattr(cli, "watched_agents", lambda *args: ([agent], {}))
    monkeypatch.setattr("caseback.ask.shutil.which", lambda b: f"/bin/{b}")
    before = git(repo, "worktree", "list", "--porcelain")
    argv = ["ask", "--worktree", "--cwd", str(repo / "src"), "--dry-run", "--json", "task"]
    assert cli.main(argv) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["status"] == "dry_run"
    plan = data["worktree"]
    assert plan["source"] == str(repo.resolve())
    assert plan["commit"] == git(repo, "rev-parse", "HEAD")
    assert plan["branch"].startswith("caseback/")
    assert Path(data["cwd"]) == Path(plan["path"]) / "src"
    assert not Path(plan["path"]).exists()
    assert git(repo, "worktree", "list", "--porcelain") == before
    assert not git(repo, "branch", "--list", "caseback/*")


def test_launch_preflight_leaves_no_worktree_when_tmux_is_missing(repo: Path) -> None:
    result = ask.ask(
        [FakeAgent("codex", "Codex")],
        "task",
        cwd=str(repo),
        worktree=True,
        which=lambda b: None if b == "tmux" else "/bin/sh",
    )
    assert "needs tmux" in result.reason
    assert not git(repo, "branch", "--list", "caseback/*")


def test_timeout_keeps_the_branch_and_reports_it(repo: Path) -> None:
    tmux = RecordingTmux()
    messages: list[str] = []
    result = ask.ask(
        [FakeAgent("codex", "Codex")],
        "task",
        cwd=str(repo),
        worktree=True,
        wait=True,
        timeout=0,
        tmux=tmux,
        load=Snapshot,
        which=lambda b: "/bin/sh",
        on_status=messages.append,
    )
    assert result.exit_code == 124
    assert result.worktree is not None
    assert result.worktree.path.is_dir()
    assert result.worktree.branch in messages[0]
    assert result.to_dict()["worktree"]["path"] == result.cwd
    [start] = [args for args in tmux.calls if args[0] == "new-window"]
    assert start[start.index("-c") + 1] == start_dir(result.cwd)


def test_tmux_failure_reports_the_retained_checkout(repo: Path) -> None:
    result = ask.ask(
        [FakeAgent("codex", "Codex")],
        "task",
        cwd=str(repo),
        worktree=True,
        tmux=Tmux(run=lambda args: None),
        which=lambda b: "/bin/sh",
    )
    assert result.exit_code == 1
    assert result.worktree is not None
    assert result.worktree.branch in result.reason
    assert result.worktree.path.is_dir()


def test_ask_toggle_only_creates_a_worktree_on_launch(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("caseback.route.shutil.which", lambda b: "/bin/sh")
    view = make_view()
    tmux = FakeTmux({})
    view.tmux = tmux
    tmux.own = Pane("%7", "$0", "@2", "/dev/ttys050")
    tmux.layout["%7"] = tmux.own
    tmux.clients, tmux.home = {"/dev/ttys090": "%7"}, "/dev/ttys090"
    view.launcher = Launcher([FakeAgent("codex", "Codex")], str(repo.parent), str(repo))
    press(view, "a")
    press(view, "\x07")
    assert view.ask_box is not None
    assert "new worktree" in "\n".join(view.ask_lines(view.ask_box, 100, 20))
    press(view, "x")
    press(view, "\r")
    assert view.start_with is not None
    tree = view.start_with.worktree
    assert tree is not None
    assert not tree.path.exists()
    view.start(fd=0, saved=None)
    assert tree.path.is_dir()
    [split] = [c for c in tmux.calls if c[0] == "split-window"]
    assert split[7] == start_dir(str(tree.path))


def test_real_tmux_runs_the_task_only_in_the_new_checkout(repo: Path, real_tmux: Run) -> None:
    program = repo.parent / "fake agent"
    program.write_text("#!/bin/sh\npwd -P > task-location\nsleep 20\n")
    program.chmod(0o700)
    result = ask.ask(
        [FakeAgent("codex", "Codex")],
        "task",
        cwd=str(repo / "src"),
        worktree=True,
        tmux=Tmux(run=real_tmux),
        which=lambda b: str(program),
    )
    assert result.exit_code == 0, result.reason
    assert result.worktree is not None
    location = Path(result.cwd) / "task-location"
    assert wait_for(lambda: location.exists() and bool(location.read_text()))
    assert location.read_text().strip() == str(result.worktree.path / "src")
    assert not (repo / "src/task-location").exists()


def test_worktree_from_a_linked_checkout_uses_its_commit(repo: Path) -> None:
    first = worktrees.plan(str(repo))
    first.create()
    git(first.path, "commit", "--allow-empty", "-qm", "new tip")
    second = worktrees.plan(str(first.path))
    second.create()
    assert second.commit == git(first.path, "rev-parse", "HEAD")
    assert second.commit != git(repo, "rev-parse", "HEAD")
    assert git(second.path, "rev-parse", "HEAD") == second.commit


def test_guard_refuses_tmux_fallback_when_the_worktree_is_gone(repo: Path) -> None:
    tree = worktrees.plan(str(repo))
    result = subprocess.run(["sh", "-c", tree.guard("touch unexpected")], cwd=repo, check=False)
    assert result.returncode == 1
    assert not (repo / "unexpected").exists()


def test_cancelling_the_dashboard_prompt_creates_nothing(repo: Path) -> None:
    view = make_view()
    view.tmux = FakeTmux({})
    view.launcher = Launcher([FakeAgent("codex", "Codex")], str(repo.parent), str(repo))
    for key in ("a", "\x07", "\x1b"):
        press(view, key)
    assert view.ask_box is None
    assert view.start_with is None
    assert not git(repo, "branch", "--list", "caseback/*")


def test_wait_closes_the_agent_and_keeps_the_checkout(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time

    from caseback.model import Status
    from test_ask import _session

    monkeypatch.setattr(time, "sleep", lambda seconds: None)
    agent = FakeAgent("codex", "Codex")
    tmux = RecordingTmux(tty_map={555: "/dev/ttys009"})
    done = _session("codex", Status.IDLE, response="Added tests", started_at=time.time())
    snapshots = iter([Snapshot(time.time()), Snapshot(time.time(), sessions=[done])])
    result = ask.ask(
        [agent],
        "task",
        cwd=str(repo),
        worktree=True,
        wait=True,
        tmux=tmux,
        load=lambda now: next(snapshots),
        which=lambda b: "/bin/sh",
        is_descendant=lambda pid, root: pid == 555 and root == 500,
    )
    assert result.closed
    assert result.response == "Added tests"
    assert result.worktree is not None
    assert git(Path(result.cwd), "branch", "--show-current") == result.worktree.branch


def test_plan_and_create_with_custom_worktree_root(repo: Path, tmp_path: Path) -> None:
    from caseback import config

    custom_root = tmp_path / "custom-worktrees"
    tree = worktrees.plan(str(repo / "src"), root_dir=custom_root)
    assert not custom_root.exists()  # plan() never writes
    assert tree.path.parent == custom_root.resolve() / repo.name
    assert tree.path.name.startswith("caseback-")
    tree.create()
    assert tree.cwd.is_dir()
    assert git(tree.cwd, "branch", "--show-current") == tree.branch

    # Relative root_dir is rejected.
    with pytest.raises(worktrees.WorktreeError, match="absolute"):
        worktrees.plan(str(repo), root_dir="relative/path")

    # Config parsing accepts absolute/tilde worktree_root and warns on relative paths.
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text(f'[teams]\nenabled = true\nworktree_root = "{custom_root}"\n')
    loaded = config.load_config(cfg_file)
    assert loaded.teams.worktree_root == str(custom_root)
    assert not loaded.warnings

    cfg_file.write_text('[teams]\nenabled = true\nworktree_root = "relative/wt"\n')
    bad = config.load_config(cfg_file)
    assert bad.teams.worktree_root == ""
    assert any("worktree_root" in w for w in bad.warnings)
