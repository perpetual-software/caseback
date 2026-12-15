"""`caseback ask`: route a prompt to the best provider, run it in tmux, and optionally wait.

Without `--wait`, `caseback ask` starts a peer session in a tmux window and returns at once.
With `--wait`, it acts as a cross-provider sub-agent: it tracks the spawned session by its
pane tty and root process tree, waits until the session finishes its turn (still visible in
caseback so you can jump in with `Enter` if it needs permission), reads its final reply from
the adapter, and closes only the session it spawned unless `--keep` is passed (its transcript
remains saved for `r`).
"""

from __future__ import annotations

import shutil
import time
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from caseback import config, events, learning, route, teams, worktrees
from caseback.agents.base import MAX_PROMPT_BYTES, Agent, clean_prompt, prompt_too_large
from caseback.agents.process import ancestors, descends_from, pid_alive
from caseback.collect import gather
from caseback.model import Session, Snapshot, Status, WaitReason
from caseback.ui.tmux import Start, Tmux, shell_line

StatusCallback = Callable[[str], None]
LoadSnapshot = Callable[[float], Snapshot]
DescendsCheck = Callable[[int, int], bool]
AliveCheck = Callable[[int], bool]

SCHEMA_VERSION = 1
# a session not on the prompt by now may be asking something first, before any conversation
# caseback could read (Codex and Claude Code ask whether to trust a folder new to them)
NOT_STARTED_SECONDS = 20.0  # of `caseback ask --json`; `route --json` and `--json` have their own
DEFAULT_WAIT_TIMEOUT = 1200.0  # seconds: long enough for a review of a large change
LAUNCH_CLOCK_SLACK = 5.0


@dataclass(frozen=True)
class AskResult:
    """Outcome of `caseback ask`."""

    status: str  # "launched", "done", "ended", "timed_out", "failed", "dry_run"
    exit_code: int
    cwd: str
    role: str
    reason: str
    agent: str = ""
    agent_name: str = ""
    model: str = ""
    read_only: bool = False
    command: tuple[str, ...] = ()
    pane_id: str = ""
    session_key: str = ""
    response: str = ""
    closed: bool = False
    worktree: worktrees.Worktree | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "status": self.status,
            "agent": self.agent or None,
            "agent_name": self.agent_name or None,
            "model": self.model or None,
            "role": self.role,
            "read_only": self.read_only,
            "cwd": self.cwd,
            "worktree": {
                "path": str(self.worktree.path),
                "branch": self.worktree.branch,
                "commit": self.worktree.commit,
                "source": str(self.worktree.source),
            }
            if self.worktree
            else None,
            "command": list(self.command),
            "pane_id": self.pane_id or None,
            "session_key": self.session_key or None,
            "closed": self.closed,
            "reason": self.reason,
            "response": self.response,
        }


def _invalid(prompt: str, cwd: str) -> str:
    if not prompt:
        return "prompt is empty"
    if prompt_too_large(prompt):
        return f"prompt is too large (limit {MAX_PROMPT_BYTES // 1024} KB)"
    if not Path(cwd).is_dir():
        return f"folder doesn't exist: {cwd}"
    return ""


def ask(
    agents: Sequence[Agent],
    prompt: str,
    *,
    cwd: str,
    role: str = "default",
    strategy: str = "",
    cfg: config.RoutingConfig | None = None,
    exclude_agents: Collection[str] = (),
    prefer_agent: str = "",
    prefer_model: str = "",
    read_only: bool | None = None,
    parent: str = "",
    dry_run: bool = False,
    worktree: bool = False,
    wait: bool = False,
    keep: bool = False,
    timeout: float | None = None,
    interval: float = 1.0,
    tmux: Tmux | None = None,
    load: LoadSnapshot | None = None,
    which: route.Which | None = None,
    on_status: StatusCallback | None = None,
    is_descendant: DescendsCheck = descends_from,
    is_alive: AliveCheck = pid_alive,
    my_pid: int = 0,
    env_keys: Sequence[str] = (),
    caller_cwd: str = "",
    caller_agents: Sequence[Agent] | None = None,
    caller_load: LoadSnapshot | None = None,
    ancestors_of: teams.AncestorsFn | None = None,
    args_of: teams.ProcessArgsFn | None = None,
) -> AskResult:
    """Route `prompt`, start the chosen session in tmux, and optionally wait for its reply."""
    finder = shutil.which if which is None else which
    cleaned = clean_prompt(prompt)
    problem = _invalid(cleaned, cwd)
    if problem:
        return AskResult("failed", 2, cwd, role, problem)

    try:
        tree = worktrees.plan(cwd) if worktree else None
    except worktrees.WorktreeError as exc:
        return AskResult("failed", 1, cwd, role, f"cannot plan worktree: {exc}")
    source = cwd
    if tree:
        cwd = str(tree.cwd)

    routing = cfg or config.load_config()
    loader = load or (lambda now: gather(agents, now, routing=routing))
    now = time.time()
    snap = loader(now)
    if my_pid > 0:
        ident_agents = caller_agents if caller_agents is not None else agents
        if caller_agents is not None:
            ident_loader = caller_load or (lambda at: gather(ident_agents, at, routing=routing))
            ident_snap = ident_loader(now)
        else:
            ident_snap = snap
        known: dict[str, str] = {}
        for agent in ident_agents:
            known.update(agent.session_certainty())
        check_tmux = tmux if tmux is not None else (Tmux() if finder("tmux") else None)
        blocked = teams.check_ask_caller(
            ident_snap,
            check_tmux,
            my_pid=my_pid,
            env_keys=env_keys,
            caller_cwd=caller_cwd or source,
            ancestors_of=ancestors if ancestors_of is None else ancestors_of,
            args_of=teams.process_args if args_of is None else args_of,
            known_sessions=known,
            now=now,
        )
        if blocked:
            return AskResult("failed", 1, cwd, role, blocked)
    decision = route.route(
        agents,
        snap,
        cwd=cwd,
        role=role,
        config=routing,
        strategy=strategy,
        history=learning.history(routing.learn, now),
        source=source,
        exclude_agents=exclude_agents,
        prefer_agent=prefer_agent,
        prefer_model=prefer_model,
        read_only=read_only,
        prompt=cleaned,
        now=now,
        which=finder,
    )
    selected = decision.selected
    if selected is None:
        return AskResult("failed", 1, cwd, role, decision.reason, read_only=decision.read_only)
    if dry_run:
        return AskResult(
            "dry_run",
            0,
            cwd,
            role,
            decision.reason,
            agent=selected.agent,
            agent_name=selected.agent_name,
            model=selected.model,
            read_only=selected.read_only,
            command=selected.command,
            worktree=tree,
        )
    return _launch_and_wait(
        agents,
        selected=selected,
        launch=learning.Launch(
            learning.project_id(source),
            role,
            selected.agent,
            selected.model,
            selected.effort,
            "manual" if prefer_agent or prefer_model else "auto",
        )
        if routing.learn
        else None,
        tree=tree,
        reason=decision.reason,
        cwd=cwd,
        role=role,
        parent=parent,
        wait=wait,
        keep=keep,
        timeout=DEFAULT_WAIT_TIMEOUT if (wait and timeout is None) else timeout,
        interval=interval,
        tmux=tmux,
        load=loader,
        which=finder,
        on_status=on_status,
        is_descendant=is_descendant,
        is_alive=is_alive,
    )


def _launch_and_wait(
    agents: Sequence[Agent],
    *,
    selected: route.RouteCandidate,
    launch: learning.Launch | None,
    tree: worktrees.Worktree | None,
    reason: str,
    cwd: str,
    role: str,
    parent: str,
    wait: bool,
    keep: bool,
    timeout: float | None,
    interval: float,
    tmux: Tmux | None,
    load: LoadSnapshot,
    which: route.Which,
    on_status: StatusCallback | None,
    is_descendant: DescendsCheck,
    is_alive: AliveCheck,
) -> AskResult:
    def failed(why: str) -> AskResult:
        return AskResult(
            "failed",
            1,
            cwd,
            role,
            why,
            agent=selected.agent,
            agent_name=selected.agent_name,
            model=selected.model,
            read_only=selected.read_only,
            command=selected.command,
        )

    runner = tmux
    if runner is None:
        if which("tmux") is None:
            return failed("caseback ask needs tmux")
        runner = Tmux()

    line = shell_line(list(selected.command), pause_on_fail=not wait, which=which)
    if line is None:
        return failed(f"can't find {selected.command[0]} on PATH")

    if tree:
        if on_status:
            on_status(f"creating worktree {tree.description}")
        try:
            tree.create()
        except worktrees.WorktreeError as exc:
            return failed(f"cannot create worktree: {exc}")
        line = tree.guard(line)

    launched_at = time.time()
    pane = runner.start_hidden_pane(
        Start(line, cwd, selected.env, parent=parent, role=role, launch=launch)
    )
    if pane is None:
        why = "couldn't start session in tmux"
        if tree:
            why += f", kept worktree {tree.description}"
        return replace(failed(why), worktree=tree)

    base = AskResult(
        "launched",
        0,
        cwd,
        role,
        reason,
        agent=selected.agent,
        agent_name=selected.agent_name,
        model=selected.model,
        read_only=selected.read_only,
        command=selected.command,
        pane_id=pane.id,
        worktree=tree,
    )
    if not wait:
        return base

    target_agent = next((a for a in agents if a.id == selected.agent), None)
    return _wait_for_reply(
        base,
        pane_id=pane.id,
        pane_tty=pane.tty,
        pane_pid=pane.pid,
        launched_at=launched_at,
        agent=target_agent,
        tmux=runner,
        load=load,
        keep=keep,
        deadline=None if timeout is None else time.time() + max(timeout, 0.0),
        interval=max(interval, 0.2),
        on_status=on_status,
        is_descendant=is_descendant,
        is_alive=is_alive,
    )


def _owns_session(
    session: Session,
    *,
    pane_id: str,
    pane_pid: int,
    launched_at: float,
    tmux: Tmux,
    is_descendant: DescendsCheck,
) -> bool:
    """Confirm `session` belongs to the exact pane we launched (not a reused tty)."""
    if session.started_at and session.started_at < launched_at - LAUNCH_CLOCK_SLACK:
        return False
    if pane_pid <= 0:
        return False
    return tmux.pane_pid(pane_id) == pane_pid and is_descendant(session.pid, pane_pid)


def _match_session(
    sessions: Sequence[Session],
    *,
    agent_id: str,
    pane_id: str,
    pane_tty: str,
    pane_pid: int,
    launched_at: float,
    tmux: Tmux,
    is_descendant: DescendsCheck,
) -> Session | None:
    live = [s for s in sessions if s.alive and s.agent == agent_id and s.pid > 0]
    if not live:
        return None
    ttys = tmux.ttys([s.pid for s in live])
    for s in live:
        if ttys.get(s.pid) != pane_tty:
            continue
        if _owns_session(
            s,
            pane_id=pane_id,
            pane_pid=pane_pid,
            launched_at=launched_at,
            tmux=tmux,
            is_descendant=is_descendant,
        ):
            return s
    return None


def _response_of(session: Session | None) -> str:
    """Only actual assistant reply text (or recap), never a tool summary."""
    if session is None or session.activity is None:
        return ""
    a = session.activity
    return a.last_response or a.recap


def _error_of(session: Session | None) -> str:
    if session is None or session.activity is None:
        return ""
    return session.activity.last_error


def _finished(session: Session, saw_busy: bool) -> bool:
    a = session.activity
    if session.status is Status.WAITING and session.waiting_for is WaitReason.PLAN:
        return a is not None and bool(a.last_response)
    if session.status is not Status.IDLE:
        return False
    if saw_busy:
        return True
    return a is not None and bool(a.last_response or a.last_error or a.turn_durations_ms)


def _pane_still_ours(tmux: Tmux, pane_id: str, pane_pid: int) -> bool:
    if pane_pid > 0:
        return tmux.pane_pid(pane_id) == pane_pid
    return tmux.pane_alive(pane_id)


def _wait_for_reply(
    base: AskResult,
    *,
    pane_id: str,
    pane_tty: str,
    pane_pid: int,
    launched_at: float,
    agent: Agent | None,
    tmux: Tmux,
    load: LoadSnapshot,
    keep: bool,
    deadline: float | None,
    interval: float,
    on_status: StatusCallback | None,
    is_descendant: DescendsCheck,
    is_alive: AliveCheck,
) -> AskResult:
    seen: Session | None = None
    saw_busy = False
    told_wait = ""
    started = told_start = False

    def close_if_owned(session: Session) -> bool:
        if keep or agent is None:
            return False
        if not _owns_session(
            session,
            pane_id=pane_id,
            pane_pid=pane_pid,
            launched_at=launched_at,
            tmux=tmux,
            is_descendant=is_descendant,
        ):
            return False
        return agent.close(session) is None

    for snap in events.follow(load, interval, deadline=deadline):
        if deadline is not None and time.time() >= deadline:
            break
        found = _match_session(
            snap.sessions,
            agent_id=base.agent,
            pane_id=pane_id,
            pane_tty=pane_tty,
            pane_pid=pane_pid,
            launched_at=launched_at,
            tmux=tmux,
            is_descendant=is_descendant,
        )
        started = started or (found is not None and found.status is not Status.NEW)
        if not (started or told_start) and time.time() - launched_at >= NOT_STARTED_SECONDS:
            told_start = True
            if on_status is not None:
                on_status(
                    f"{base.agent_name} hasn't started on the prompt yet: it may be asking you "
                    f"something first (whether to trust this folder, say) in tmux pane {pane_id}"
                )
        if found is not None:
            seen = found
            if found.status in (Status.BUSY, Status.WATCHING):
                saw_busy = True
            elif (
                found.status is Status.WAITING
                and found.waiting_for is not WaitReason.PLAN
                and on_status is not None
            ):
                why = found.waiting_for.value if found.waiting_for else "input"
                if why != told_wait:
                    told_wait = why
                    on_status(f"{base.agent_name} is waiting on you ({why}) in tmux pane {pane_id}")
            if _finished(found, saw_busy):
                reply = _response_of(found)
                err = _error_of(found)
                closed = close_if_owned(found)
                if not reply:  # an error, or a turn stopped (a call declined, Esc)
                    return replace(
                        base,
                        status="failed",
                        exit_code=1,
                        reason=f"{base.agent_name}: {err}"
                        if err
                        else f"{base.agent_name} finished its turn without a reply",
                        session_key=found.key,
                        closed=closed,
                    )
                return replace(
                    base,
                    status="done",
                    exit_code=0,
                    session_key=found.key,
                    response=reply,
                    closed=closed,
                )
        elif seen is not None:
            # don't mistake one missed ps/poll for the session ending while it's still alive
            if _pane_still_ours(tmux, pane_id, pane_pid) or is_alive(seen.pid):
                continue
            reply = _response_of(seen)
            err = _error_of(seen)
            ok = bool(reply) and not err
            return replace(
                base,
                status="ended" if ok else "failed",
                exit_code=0 if ok else 1,
                reason=base.reason
                if ok
                else (
                    f"{base.agent_name}: {err}"
                    if err
                    else f"{base.agent_name} ended before replying"
                ),
                session_key=seen.key,
                response=reply,
            )
        elif not _pane_still_ours(tmux, pane_id, pane_pid):
            return replace(
                base,
                status="failed",
                exit_code=1,
                reason=f"{base.agent_name} exited before starting a session",
            )

    return replace(
        base,
        status="timed_out",
        exit_code=events.TIMED_OUT,
        reason=f"timed out waiting for a reply; it's still running in tmux pane {pane_id}",
        session_key=seen.key if seen is not None else "",
        response=_response_of(seen),
    )
