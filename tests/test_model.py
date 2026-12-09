from __future__ import annotations

from caseback.model import Session, Status, sort_sessions

from conftest import NOW


def session(key: str, status: Status, since: float = NOW, started: float = NOW) -> Session:
    return Session(
        agent="x", agent_name="X", session_id=key, pid=1, cwd="/w", status=status,
        raw_status=status.value, alive=True, started_at=started, status_since=since,
    )  # fmt: skip


def keys(sessions: list[Session]) -> list[str]:
    return [s.session_id for s in sessions]


def test_the_longest_wait_comes_first() -> None:
    sessions = [
        session("busy", Status.BUSY),
        session("waiting 1m", Status.WAITING, since=NOW - 60),
        session("waiting 9m", Status.WAITING, since=NOW - 540),
    ]
    assert keys(sort_sessions(sessions)) == ["waiting 9m", "waiting 1m", "busy"]


def test_done_sessions_follow_the_waiting_ones() -> None:
    sessions = [
        session("idle", Status.IDLE, since=NOW - 3600),
        session("busy", Status.BUSY),
        session("done 5m", Status.IDLE, since=NOW - 300),
        session("done 1m", Status.IDLE, since=NOW - 60),
        session("waiting", Status.WAITING),
    ]
    done = {"x:done 5m", "x:done 1m"}
    assert keys(sort_sessions(sessions, done)) == ["waiting", "done 5m", "done 1m", "busy", "idle"]
    # without a viewer nothing is done, so busy comes straight after waiting
    assert keys(sort_sessions(sessions))[:2] == ["waiting", "busy"]


def test_only_idle_sessions_can_be_done() -> None:
    sessions = [session("idle", Status.IDLE), session("busy again", Status.BUSY, started=NOW - 9)]
    assert keys(sort_sessions(sessions, {"x:busy again"})) == ["busy again", "idle"]
