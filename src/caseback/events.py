"""What changed between two looks at the sessions, as events, for scripts.

`caseback --watch` prints the sessions once, then one JSON line per change, for as
long as it runs. `caseback wait` blocks until a session it is asked about needs you,
finishes, or the like, prints that session, and exits. Both read the same snapshots
as the dashboard, every `--interval` seconds; a change that comes and goes between
two looks isn't seen.

Each line has `schema_version` (that of `--json`) and `event`:

- `snapshot`: the first line, with every session, as `--json` prints them;
- `started`, `ended`: a session appeared or went;
- `needs-you`: it started waiting for you (`waiting_for` says why);
- `done`: it finished its work (busy or watching, now idle);
- `status`: any other change of status.

Every event but `snapshot` has `at`, `session` (as in `--json`) and `previous_status`.
"""

from __future__ import annotations

import json
import select
import time
from collections.abc import Callable, Iterator
from typing import Any

from caseback.export import SCHEMA_VERSION, session_json, snapshot_dict
from caseback.model import Session, Snapshot, Status, matches

WORKING = (Status.BUSY, Status.WATCHING)
EVENTS = ("started", "ended", "needs-you", "done", "status")
# what `caseback wait --for` waits for; "attention" is needs-you or done
WAITS = ("attention", "needs-you", "done", "idle", "ended")
TIMED_OUT = 124  # as `timeout` exits


def changes(before: dict[str, Session], snap: Snapshot) -> list[dict[str, Any]]:
    """The events between two looks, in the order of the sessions."""
    now = {s.key: s for s in snap.sessions if s.alive}
    out: list[dict[str, Any]] = []
    for key, s in now.items():
        old = before.get(key)
        if old is None:
            kind = "started"
        elif s.status is old.status and s.waiting_for is old.waiting_for:
            continue
        elif s.status is Status.WAITING:
            kind = "needs-you"
        elif s.status is Status.IDLE and old.status in WORKING:
            kind = "done"
        else:
            kind = "status"
        out.append(_event(kind, snap.taken_at, s, old))
    for key, old in before.items():
        if key not in now:
            out.append(_event("ended", snap.taken_at, old, old))
    return out


def _event(kind: str, at: float, s: Session, old: Session | None) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "event": kind,
        "at": at,
        "previous_status": old.status.value if old is not None and kind != "started" else None,
        "session": session_json(s),
    }


def follow(
    load: Callable[[float], Snapshot], interval: float, *, deadline: float | None = None
) -> Iterator[Snapshot]:
    """A snapshot now, then one every `interval` seconds, until `deadline` (or for ever)."""
    while True:
        started = time.time()
        yield load(started)
        wait_for = max(interval - (time.time() - started), 0.05)
        if deadline is not None:
            left = deadline - time.time()
            if left <= 0:
                return
            if left <= wait_for:
                time.sleep(left)
                return
        time.sleep(wait_for)
        if deadline is not None and time.time() >= deadline:
            return


def reader_gone(fd: int) -> bool:
    """Whether nothing reads from `fd` any more (a pipe whose reader has closed), so a
    watch with nothing to write still ends when, say, `head` has had its lines."""
    try:
        poller = select.poll()
        poller.register(fd, select.POLLOUT)
        return any(ev & (select.POLLERR | select.POLLHUP) for _, ev in poller.poll(0))
    except (OSError, ValueError, AttributeError):
        return False


def watch(
    snapshots: Iterator[Snapshot],
    write: Callable[[str], None],
    gone: Callable[[], bool] = lambda: False,
) -> None:
    """Write the first snapshot, then each change, a JSON line each, until `gone`."""
    before: dict[str, Session] | None = None
    for snap in snapshots:
        if gone():
            return
        if before is None:
            write(json.dumps({"event": "snapshot", **snapshot_dict(snap)}))
        else:
            for event in changes(before, snap):
                write(json.dumps(event))
        before = {s.key: s for s in snap.sessions if s.alive}


def wait(
    snapshots: Iterator[Snapshot], *, until: str, query: str, deadline: float | None = None
) -> dict[str, Any] | None:
    """The first event that is what was asked for, for a session `query` matches;
    None if `deadline` passes first. `needs-you` and `idle` are met by a session
    already so; `done` and `ended` only by a change after the first look."""
    before: dict[str, Session] | None = None
    for snap in snapshots:
        if deadline is not None and time.time() >= deadline:
            return None
        mine = Snapshot(snap.taken_at, sessions=[s for s in snap.sessions if matches(s, query)])
        if before is None:
            for s in mine.sessions:
                if s.alive and _already(until, s):
                    return _event(_kind(s), snap.taken_at, s, None)
        else:
            for event in changes(before, mine):
                if _wanted(until, event):
                    return event
        before = {s.key: s for s in mine.sessions if s.alive}
    return None


def _already(until: str, s: Session) -> bool:
    waiting = s.status is Status.WAITING
    return (until in ("needs-you", "attention") and waiting) or (
        until == "idle" and s.status is Status.IDLE
    )


def _kind(s: Session) -> str:
    return "needs-you" if s.status is Status.WAITING else "status"


def _wanted(until: str, event: dict[str, Any]) -> bool:
    kind, status = str(event["event"]), str(event["session"]["status"])
    if until == "attention":
        return kind in ("needs-you", "done")
    if until == "idle":
        return kind != "ended" and status == Status.IDLE.value
    return kind == until
