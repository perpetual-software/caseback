from __future__ import annotations

import shutil
import subprocess
import threading
from pathlib import Path

import pytest

from caseback import gitdiff
from caseback.gitdiff import Changes, Watcher

from conftest import NOW


def git(folder: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(folder), *args], check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    if shutil.which("git") is None:
        pytest.skip("git isn't installed")
    git(tmp_path, "init", "-q")
    git(tmp_path, "config", "user.email", "dev@example.invalid")
    git(tmp_path, "config", "user.name", "Dev")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text("one\ntwo\nthree\n")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-qm", "first")
    return tmp_path


def test_uncommitted_changes_are_read_from_the_folder_down(repo: Path) -> None:
    (repo / "src" / "a.py").write_text("one\n2\nthree\nfour\n")
    (repo / "src" / "b.py").write_text("new\n")
    changes = gitdiff.read(str(repo / "src"), now=NOW)
    assert changes == Changes({"a.py": (2, 1)}, ("b.py",), NOW)
    assert (changes.added, changes.removed) == (2, 1)


def test_git_doesnt_lock_or_rewrite_the_index(repo: Path) -> None:
    git(repo, "config", "diff.autoRefreshIndex", "true")
    index = repo / ".git" / "index"
    (repo / "src" / "a.py").touch()  # a stat change git would otherwise note in the index
    before = index.stat().st_mtime_ns
    gitdiff.read(str(repo))
    assert index.stat().st_mtime_ns == before
    assert not (repo / ".git" / "index.lock").exists()


def test_a_repositorys_settings_cant_make_it_run_anything(repo: Path, tmp_path: Path) -> None:
    ran = tmp_path / "ran"
    hook = f"touch {ran}"
    git(repo, "config", "diff.external", hook)
    git(repo, "config", "core.fsmonitor", hook)
    git(repo, "config", "core.pager", hook)
    (repo / ".gitattributes").write_text("*.py diff=conv filter=lfsish\n*.txt filter=other\n")
    git(repo, "config", "diff.conv.textconv", hook)
    git(repo, "config", "filter.lfsish.clean", f"sh -c '{hook}; cat'")
    git(repo, "config", "filter.lfsish.required", "true")
    git(repo, "config", "filter.other.process", hook)
    (repo / "notes.txt").write_text("new\n")
    (repo / "src" / "a.py").write_text("changed\n")
    assert gitdiff.read(str(repo)) is not None
    assert not ran.exists()


def test_outside_a_repository_there_is_nothing(tmp_path: Path) -> None:
    assert gitdiff.read(str(tmp_path)) is None


def test_numstat_records() -> None:
    text = "3\t1\tsrc/a.py\0-\t-\timg.png\0not a record\0" + '2\t0\tcafé "x".py\0'
    assert gitdiff.parse_numstat(text) == {
        "src/a.py": (3, 1), "img.png": (0, 0), 'café "x".py': (2, 0),
    }  # fmt: skip


def test_odd_file_names_come_through_as_they_are(repo: Path) -> None:
    (repo / "src" / "café.py").write_text("x\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "two")
    (repo / "src" / "café.py").write_text("y\n")
    (repo / "src" / "a b.py").write_text("new\n")
    changes = gitdiff.read(str(repo / "src"))
    assert changes is not None
    assert (changes.files, changes.new) == ({"café.py": (1, 1)}, ("a b.py",))


def test_the_watcher_reads_in_the_background_at_most_every_so_often() -> None:
    reads: list[str] = []

    def reader(folder: str) -> Changes:
        reads.append(folder)
        return Changes({"a.py": (1, 0)})

    watcher = Watcher(reader)
    assert watcher.get("/w", NOW) is None  # asked; not known yet
    for thread in threading.enumerate():
        if thread.daemon and thread.is_alive() and thread.name != "MainThread":
            thread.join(1)
    assert watcher.get("/w", NOW + 1) == Changes({"a.py": (1, 0)})
    assert reads == ["/w"]  # fresh enough: not read again
    watcher.get("/w", NOW + gitdiff.FRESH_SECONDS)
    assert len(reads) in (1, 2)  # read again, in the background


def test_fresh_reads_now_unless_a_recent_read_will_do() -> None:
    reads: list[str] = []

    def reader(folder: str) -> Changes:
        reads.append(folder)
        return Changes({"a.py": (len(reads), 0)}, at=NOW)

    watcher = Watcher(reader)
    assert watcher.fresh("/w", NOW) == Changes({"a.py": (1, 0)}, at=NOW)  # never read: now
    assert watcher.fresh("/w", NOW + 1) == Changes({"a.py": (1, 0)}, at=NOW)  # recent
    assert watcher.fresh("/w", NOW + gitdiff.FRESH_SECONDS) == Changes({"a.py": (2, 0)}, at=NOW)
    assert watcher.found["/w"] == Changes({"a.py": (2, 0)}, at=NOW)
