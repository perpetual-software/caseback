from __future__ import annotations

import json
import os
import time
from collections.abc import Iterator
from dataclasses import replace

import pytest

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


def test_wait_times_out_when_an_in_flight_scan_finishes_past_the_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [NOW]
    waiting = with_status(busy_first(), 0, Status.WAITING, waiting_for=WaitReason.QUESTION)

    def slow_scan() -> Iterator[Snapshot]:
        clock[0] += 3.0  # a 3s scan finishes after a 1s deadline
        yield snap(NOW, waiting)

    monkeypatch.setattr(time, "time", lambda: clock[0])
    assert events.wait(slow_scan(), until="needs-you", query="", deadline=NOW + 1.0) is None


def test_follow_respects_deadline_without_scanning_past_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [NOW]
    slept: list[float] = []

    def fake_sleep(seconds: float) -> None:
        slept.append(seconds)
        clock[0] += seconds

    def slow_load(at: float) -> Snapshot:
        clock[0] += 0.2
        return snap(at, [])

    monkeypatch.setattr(time, "time", lambda: clock[0])
    monkeypatch.setattr(time, "sleep", fake_sleep)

    # timeout shorter than interval: initial scan only, sleep until deadline, no second scan
    snaps = list(events.follow(slow_load, interval=10.0, deadline=NOW + 1.0))
    assert len(snaps) == 1
    assert slept == [pytest.approx(0.8)]

    # timeout of 3s with 2s interval: scans at t=0 and t=2, never a third scan at t=3
    clock[0], slept[:] = NOW, []
    snaps = list(events.follow(slow_load, interval=2.0, deadline=NOW + 3.0))
    assert len(snaps) == 2
    assert slept == [pytest.approx(1.8), pytest.approx(0.8)]

    # zero timeout: still performs the initial scan and returns without sleeping
    clock[0], slept[:] = NOW, []
    snaps = list(events.follow(slow_load, interval=2.0, deadline=NOW))
    assert len(snaps) == 1
    assert slept == []


def test_numbers_no_json_can_hold_are_null() -> None:
    from caseback.export import dumps

    assert json.loads(
        dumps({"a": [float("nan"), float("inf"), 1.5], "b": {"c": -float("inf")}})
    ) == {
        "a": [None, None, 1.5],
        "b": {"c": None},
    }
