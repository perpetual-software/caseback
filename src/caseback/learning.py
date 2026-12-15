"""Opt-in local usage measurements. Only the live dashboard observes turns."""

from __future__ import annotations

import hashlib
import math
import os
import re
import secrets
import sqlite3
import time
from collections import Counter, defaultdict
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from statistics import median

from caseback.agents.base import AGENT_ID, plain_model_id
from caseback.agents.io import cache_path, lock_file
from caseback.model import STALE_LIMITS, Session, Snapshot, Status, UsageLimits

# Provider, model, effort, role, plan digest and window label.
CostKey = tuple[str, str, str, str, str, str]
DAY = 86400
RETENTION = 30 * DAY
MIN_SAMPLES = 3
MIN_PERCENT = 0.0001
BUSY_TIMEOUT = 0.5
ERRORS = (OSError, sqlite3.Error, ValueError, TypeError, OverflowError)
SCHEMA_VERSION = 2
TEAM_ID = re.compile(r"^[0-9a-f]{32}$")


def digest(value: str) -> str:
    return hashlib.sha256(os.fsencode(value)).hexdigest()


def project_id(cwd: str) -> str:
    """Share choices within a checkout. No path or repository name goes on disk."""
    try:
        here = Path(cwd).resolve()
        for folder in (here, *here.parents):
            if (folder / ".git").exists():
                return digest(str(folder))
        return digest(str(here))
    except (OSError, ValueError, RuntimeError):
        return digest(cwd)


SCHEMA = {
    "launches": """at REAL, id TEXT PRIMARY KEY, project TEXT, role TEXT, agent TEXT,
                   model TEXT, effort TEXT, kind TEXT, team TEXT NOT NULL DEFAULT ''""",
    "turns": """at REAL, id TEXT, agent TEXT, model TEXT, effort TEXT, role TEXT,
                plan TEXT, window TEXT, cost REAL, PRIMARY KEY(id, window)""",
    "activity": """at REAL, session TEXT, agent TEXT, model TEXT, total INTEGER,
                   delta INTEGER, team TEXT NOT NULL DEFAULT '',
                   PRIMARY KEY(session, total)""",
    "resets": """at REAL, agent TEXT, window TEXT, unused REAL, PRIMARY KEY(agent, window, at)""",
}


def path() -> Path:
    return cache_path("usage", "history.sqlite3")


@contextmanager
def reader() -> Iterator[sqlite3.Connection]:
    """One consistent read snapshot, including while another dashboard is writing."""
    uri = path().absolute().as_uri() + "?mode=ro"
    db = sqlite3.connect(uri, uri=True, timeout=BUSY_TIMEOUT)
    try:
        db.execute("BEGIN")
        yield db
    finally:
        db.close()


def _has_column(db: sqlite3.Connection, table: str, column: str) -> bool:
    rows = db.execute(f"PRAGMA table_info({table})").fetchall()
    return any(row[1] == column for row in rows)


def _initialize(db: sqlite3.Connection, target: Path) -> None:
    # Switching from a rollback journal to WAL requires an exclusive lock. Serialize
    # first opens and schema upgrades across dashboards.
    with lock_file(target):
        version = int(db.execute("PRAGMA user_version").fetchone()[0])
        if version >= SCHEMA_VERSION:
            return
        if version == 0:
            db.execute("PRAGMA journal_mode=WAL")
            with db:
                db.execute("BEGIN IMMEDIATE")
                for table, columns in SCHEMA.items():
                    db.execute(f"CREATE TABLE IF NOT EXISTS {table} ({columns})")
                    db.execute(f"CREATE INDEX IF NOT EXISTS {table}_at ON {table}(at)")
                db.execute("CREATE INDEX IF NOT EXISTS activity_team ON activity(team)")
                db.execute("CREATE TABLE IF NOT EXISTS maintenance (pruned_at REAL)")
                if not db.execute("SELECT 1 FROM maintenance").fetchone():
                    db.execute("INSERT INTO maintenance VALUES (NULL)")
                db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            return
        with db:
            db.execute("BEGIN IMMEDIATE")
            if version < 2:
                if not _has_column(db, "launches", "team"):
                    db.execute("ALTER TABLE launches ADD COLUMN team TEXT NOT NULL DEFAULT ''")
                if not _has_column(db, "activity", "team"):
                    db.execute("ALTER TABLE activity ADD COLUMN team TEXT NOT NULL DEFAULT ''")
                db.execute("CREATE INDEX IF NOT EXISTS activity_team ON activity(team)")
            db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")


@contextmanager
def database(now: float) -> Iterator[sqlite3.Connection]:
    """Serialize read-modify-write operations and prune at most once an hour."""
    target = path()
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not target.exists():
        target.touch(mode=0o600, exist_ok=True)
    db = sqlite3.connect(target, timeout=BUSY_TIMEOUT)
    try:
        if int(db.execute("PRAGMA user_version").fetchone()[0]) < SCHEMA_VERSION:
            _initialize(db, target)
        with db:
            db.execute("BEGIN IMMEDIATE")
            last = db.execute("SELECT pruned_at FROM maintenance").fetchone()[0]
            if last is None or now - last >= 3600 or now < last:
                for table in SCHEMA:
                    db.execute(f"DELETE FROM {table} WHERE at < ?", (now - RETENTION,))
                db.execute("UPDATE maintenance SET pruned_at=?", (now,))
            yield db
    finally:
        db.close()


def clear() -> None:
    if path().exists():
        with database(time.time()) as db:
            for table in SCHEMA:
                db.execute(f"DELETE FROM {table}")


@dataclass(frozen=True)
class Launch:
    project: str
    role: str
    agent: str
    model: str
    effort: str
    kind: str  # auto, override or manual
    team: str = ""  # opaque 32-hex Caseback team id, or ""

    def record(self) -> str:
        """Called only after tmux created a pane. Return its opaque correlation id."""
        if self.model and not plain_model_id(self.model):
            return ""
        team_id = self.team if TEAM_ID.fullmatch(self.team) else ""
        uid = secrets.token_hex(16)
        now = time.time()
        try:
            with database(now) as db:
                db.execute(
                    "INSERT INTO launches (at,id,project,role,agent,model,effort,kind,team) "
                    "VALUES (?,?,?,?,?,?,?,?,?)",
                    (
                        now,
                        uid,
                        self.project,
                        self.role,
                        self.agent,
                        self.model,
                        self.effort,
                        self.kind,
                        team_id,
                    ),
                )
        except ERRORS:
            return ""
        return uid


@dataclass(frozen=True)
class Estimate:
    remaining: int
    window: str
    samples: int
    percent: float

    @property
    def confidence(self) -> str:
        return "moderate" if self.samples >= 10 else "low"


def typical_cost(values: list[float]) -> float | None:
    """Median percentage per turn, when the reports have enough precision."""
    if len(values) < MIN_SAMPLES:
        return None
    cost = median(values)
    return cost if cost >= MIN_PERCENT else None


@dataclass
class History:
    launches: dict[str, Launch] = field(default_factory=dict)
    costs: dict[CostKey, list[float]] = field(default_factory=dict)
    error: str = ""

    def suggestion(self, project: str, role: str) -> tuple[str, str] | None:
        picks = Counter(
            (p.agent, p.model)
            for p in self.launches.values()
            if p.project == project and p.role == role and p.kind in ("override", "manual")
        )
        if picks:
            (agent, model), count = picks.most_common(1)[0]
            if (
                count >= MIN_SAMPLES
                and count * 2 > picks.total()
                and AGENT_ID.fullmatch(agent)
                and (not model or plain_model_id(model))
            ):
                return agent, model
        return None

    def estimate(
        self, limits: UsageLimits, model: str, effort: str, role: str, now: float
    ) -> Estimate | None:
        if not fresh(limits, now):
            return None
        estimates = []
        for w in limits.alert_windows or limits.windows:
            if w.resets_at <= now or not 0 <= w.used_percent < 100:
                continue
            key = (limits.agent, model, effort, role, digest(limits.plan), w.label)
            values = self.costs.get(key, [])
            if (cost := typical_cost(values)) is not None:
                ratio = (100 - w.used_percent) / cost
                if not math.isfinite(ratio):
                    continue
                remaining = math.floor(ratio)
                estimates.append(Estimate(remaining, w.label, len(values), cost))
        return min(estimates, key=lambda e: e.remaining, default=None)


def history(enabled: bool, now: float) -> History:
    try:
        if not enabled or not path().exists():
            return History()
        with reader() as db:
            since = now - RETENTION
            launches = {
                uid: Launch(*fields)
                for uid, *fields in db.execute(
                    "SELECT id,project,role,agent,model,effort,kind FROM launches WHERE at>=?",
                    (since,),
                )
            }
            costs: dict[CostKey, list[float]] = defaultdict(list)
            for agent, model, effort, role, plan, window, cost in db.execute(
                "SELECT agent,model,effort,role,plan,window,cost FROM turns WHERE at>=?",
                (since,),
            ):
                if isinstance(cost, (int, float)) and 0 <= cost <= 100:
                    costs[agent, model, effort, role, plan, window].append(cost)
            return History(launches, dict(costs))
    except ERRORS:
        return History(error="Can't read usage history")


def fresh(limits: UsageLimits, now: float) -> bool:
    return limits.captured_at > 0 and 0 <= now - limits.captured_at <= STALE_LIMITS


@dataclass
class Turn:
    key: str
    prompt: float
    before: UsageLimits
    model: str = ""


def _model(s: Session) -> str:
    model = s.activity.model_id if s.activity else ""
    return model if plain_model_id(model) else ""


class Observer:
    """Watch successive snapshots. Never reconstruct a turn across a dashboard restart."""

    def __init__(self) -> None:
        self.previous: Snapshot | None = None
        self.pending: dict[str, Turn] = {}
        self.tainted: dict[str, float] = {}
        self.history = History()
        self.loaded_at = 0.0
        self.tags: set[str] = set()

    def observe(
        self,
        snap: Snapshot,
        tags: dict[str, str],
        team_tags: Mapping[str, str] | None = None,
    ) -> None:
        now = snap.taken_at
        prev, self.previous = self.previous, snap
        new_tags = set(tags.values())
        if not prev or now - self.loaded_at >= 30 or new_tags - self.tags:
            self.history = history(True, now)
            self.loaded_at = now
        self.tags = new_tags
        if prev and now == prev.taken_at:
            return
        if not prev or not 0 < now - prev.taken_at <= 60:
            self.pending.clear()
            return
        old = {s.key: s for s in prev.sessions if s.alive}
        rows = []
        teams_map = team_tags or {}
        for s in snap.sessions:
            last = old.get(s.key)
            if not (s.alive and s.activity):
                continue
            if not last and s.started_at <= prev.taken_at:
                continue  # existing session newly visible, no reliable baseline
            total = s.activity.tokens.output
            baseline = last.activity.tokens.output if last and last.activity else 0
            if total > baseline:
                raw_team = teams_map.get(s.key, "")
                team_id = raw_team if TEAM_ID.fullmatch(raw_team) else ""
                rows.append(
                    (now, digest(s.key), s.agent, _model(s), total, total - baseline, team_id)
                )
        limits = {lim.agent: lim for lim in snap.limits}
        turns, resets = [], []
        for agent in self.pending.keys() - limits.keys():
            self.pending.pop(agent)
            self.tainted[agent] = now
        for before in prev.limits:
            agent = before.agent
            after = limits.get(agent)
            if (
                not after
                or agent in snap.unread
                or agent in prev.unread
                or before.plan != after.plan
                or after.captured_at < before.captured_at
                or not fresh(before, prev.taken_at)
                or not fresh(after, now)
            ):
                self.pending.pop(agent, None)
                self.tainted[agent] = now
                continue
            windows = {w.label: w for w in after.alert_windows or after.windows}
            for w in before.alert_windows or before.windows:
                new = windows.get(w.label)
                if (
                    new
                    and before.captured_at < w.resets_at <= after.captured_at < new.resets_at
                    and w.resets_at - before.captured_at <= STALE_LIMITS
                    and 0 <= w.used_percent <= 100
                ):
                    resets.append((w.resets_at, agent, w.label, 100 - w.used_percent))
            finished = self._completed(before, after, snap, old, prev.taken_at)
            if finished:
                turn, session = finished
                launch = self.history.launches.get(tags.get(session.key, ""))
                if launch and launch.agent != agent:
                    continue
                model = _model(session)
                if (
                    launch
                    and launch.model
                    and model != launch.model
                    and not (agent == "claude" and model.startswith(f"claude-{launch.model}-"))
                ):
                    continue
                role = launch.role if launch else "default"
                effort = launch.effort if launch else ""
                # An empty launch model is a deliberate CLI default, also used by route().
                # Only untracked sessions fall back to the observed model ID.
                name = launch.model if launch else model
                uid = digest(f"{turn.key}:{turn.prompt}")
                for w in turn.before.alert_windows or turn.before.windows:
                    new = windows.get(w.label)
                    if (
                        new
                        and new.resets_at == w.resets_at > now
                        and 0 <= w.used_percent <= new.used_percent <= 100
                    ):
                        turns.append(
                            (
                                now,
                                uid,
                                agent,
                                name,
                                effort,
                                role,
                                digest(after.plan),
                                w.label,
                                new.used_percent - w.used_percent,
                            )
                        )
        if not (rows or turns or resets):
            return
        try:
            with database(now) as db:
                # Two dashboards may see the same session at different polling rates.
                for at, session_hash, agent, model, total, delta, team_id in rows:
                    seen = (
                        db.execute(
                            "SELECT max(total) FROM activity WHERE session=?", (session_hash,)
                        ).fetchone()[0]
                        or 0
                    )
                    if total > seen:
                        db.execute(
                            "INSERT INTO activity (at,session,agent,model,total,delta,team) "
                            "VALUES (?,?,?,?,?,?,?)",
                            (
                                at,
                                session_hash,
                                agent,
                                model,
                                total,
                                min(delta, total - seen),
                                team_id,
                            ),
                        )
                db.executemany("INSERT OR IGNORE INTO turns VALUES (?,?,?,?,?,?,?,?,?)", turns)
                db.executemany("INSERT OR IGNORE INTO resets VALUES (?,?,?,?)", resets)
            if turns:
                self.history = history(True, now)
        except ERRORS:
            self.history.error = "Can't save usage history"

    def _completed(
        self,
        before: UsageLimits,
        after: UsageLimits,
        snap: Snapshot,
        old: dict[str, Session],
        since: float,
    ) -> tuple[Turn, Session] | None:
        agent = before.agent
        active = [s for s in snap.sessions if s.agent == agent and s.alive]
        changed = [
            s for s in active if s.activity and since < s.activity.last_prompt_at <= snap.taken_at
        ]
        turn = self.pending.get(agent)
        if not turn and len(changed) == 1 and before.captured_at >= self.tainted.get(agent, 0):
            first = changed[0]
            assert first.activity
            last = old.get(first.key)
            if last and (
                last.status in (Status.BUSY, Status.WAITING, Status.WATCHING)
                or (last.activity and last.activity.last_response_at > before.captured_at)
            ):
                self.tainted[agent] = snap.taken_at
                return None
            turn = Turn(first.key, first.activity.last_prompt_at, before)
            self.pending[agent] = turn
        # Count both sides of a refresh, including a busy neighbour that has since exited.
        others = [
            s
            for s in (*old.values(), *active)
            if s.agent == agent and (not turn or s.key != turn.key)
        ]
        if any(
            s.status in (Status.BUSY, Status.WAITING, Status.WATCHING)
            or (
                s.activity
                and max(s.activity.last_written, s.activity.last_prompt_at)
                > (turn.before if turn else before).captured_at
            )
            for s in others
        ):
            self.pending.pop(agent, None)
            self.tainted[agent] = snap.taken_at
            return None
        if not turn:
            return None
        matches = [s for s in active if s.key == turn.key]
        session = matches[0] if len(matches) == 1 else None
        a = session.activity if session else None
        if (
            not session
            or not a
            or a.last_prompt_at != turn.prompt
            or a.agents_running
            or a.last_error
            or (turn.model and turn.model != _model(session))
        ):
            self.pending.pop(agent, None)
            self.tainted[agent] = snap.taken_at
            return None
        if a.last_response_at >= turn.prompt and _model(session):
            turn.model = _model(session)
        # A final token report can precede the turn-closed event by a few ms.
        end = a.last_response_at if a.last_response_at >= turn.prompt else a.last_turn_end
        if session.status != Status.IDLE or end < turn.prompt or after.captured_at < end:
            return None
        self.pending.pop(agent, None)
        self.tainted[agent] = end
        return (turn, session) if _model(session) else None
