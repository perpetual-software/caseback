from __future__ import annotations

import json
import os
from collections.abc import Iterator
from dataclasses import replace

from caseback import demo, events
from caseback.model import Session, Snapshot, Status, WaitReason

from conftest import NOW


def sessions() -> list[Session]:
    return [s for s in demo.sessions(NOW, "/home/dev", started=NOW) if s.alive]


def snap(at: float, ss: list[Session]) -> Snapshot:
    return Snapshot(at, sessions=ss)


def with_status(ss: list[Session], i: int, status: Status, **more: object) -> list[Session]:
    return [replace(s, status=status, **more) if n == i else s for n, s in enumerate(ss)]  # type: ignore[arg-type]


def busy_first() -> list[Session]:
    return with_status(sessions(), 0, Status.BUSY, waiting_for=None)


def test_each_kind_of_change_is_an_event() -> None:
    before = {s.key: s for s in busy_first()}
    first = busy_first()[0]
    cases = [
        (with_status(busy_first(), 0, Status.IDLE), "done"),
        (
            with_status(busy_first(), 0, Status.WAITING, waiting_for=WaitReason.PERMISSION),
            "needs-you",
        ),
        (with_status(busy_first(), 0, Status.WATCHING), "status"),
        (busy_first()[1:], "ended"),
    ]
    for now, kind in cases:
        [event] = events.changes(before, snap(NOW + 2, now))
        assert (event["event"], event["session"]["session_id"]) == (kind, first.session_id)
        assert event["previous_status"] == "busy"
        assert event["at"] == NOW + 2
    [event] = events.changes({s.key: s for s in busy_first()[1:]}, snap(NOW, busy_first()))
    assert (event["event"], event["previous_status"]) == ("started", None)
    assert events.changes(before, snap(NOW, busy_first())) == []  # nothing changed


def test_watch_writes_the_sessions_then_each_change() -> None:
    lines: list[str] = []
    looks = iter([snap(NOW, busy_first()), snap(NOW + 2, busy_first()),
                  snap(NOW + 4, with_status(busy_first(), 0, Status.IDLE))])  # fmt: skip
    events.watch(looks, lines.append)
    first, done = (json.loads(line) for line in lines)
    assert first["event"] == "snapshot"
    assert len(first["sessions"]) == len(busy_first())
    assert done["event"] == "done"


def test_watch_ends_when_its_reader_has_gone() -> None:
    def looks() -> Iterator[Snapshot]:
        while True:
            yield snap(NOW, busy_first())

    lines: list[str] = []
    events.watch(looks(), lines.append, gone=lambda: len(lines) > 0)
    assert len(lines) == 1

    r, w = os.pipe()
    assert not events.reader_gone(w)
    os.close(r)
    assert events.reader_gone(w)
    os.close(w)


def test_wait_for_needs_you_or_idle_takes_a_session_already_so() -> None:
    now = with_status(busy_first(), 0, Status.WAITING, waiting_for=WaitReason.QUESTION)
    found = events.wait(iter([snap(NOW, now)]), until="needs-you", query="")
    assert found is not None
    assert found["event"] == "needs-you"


def test_wait_for_done_needs_it_to_finish_after_waiting_starts() -> None:
    target = busy_first()[0]
    words = target.label.split()[0]
    idle = with_status(busy_first(), 0, Status.IDLE)
    assert events.wait(iter([snap(NOW, idle)]), until="done", query=words) is None
    looks = iter([snap(NOW, busy_first()), snap(NOW + 2, idle)])
    found = events.wait(looks, until="done", query=words)
    assert found is not None
    assert (found["event"], found["session"]["session_id"]) == ("done", target.session_id)


def test_wait_only_for_sessions_the_words_match() -> None:
    idle = with_status(busy_first(), 0, Status.IDLE)
    looks = iter([snap(NOW, busy_first()), snap(NOW + 2, idle)])
    assert events.wait(looks, until="done", query="no-such-words-anywhere") is None


def test_wait_gives_up_at_its_deadline() -> None:
    def looks() -> Iterator[Snapshot]:
        while True:
            yield snap(NOW, busy_first())

    assert events.wait(looks(), until="done", query="", deadline=0) is None
