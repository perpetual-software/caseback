"""`caseback send`: type a message into a session that is already running, in its tmux pane.

`caseback ask` starts a new session; `send` reaches one that has the context already, such
as the session working on the pull request a fix belongs in. An agent can run it from its
own shell, so it no longer has to hand the message to you to paste.

It is off until `[send] enabled = true` is in config.toml, and then types only into a
session that:

- is waiting for its next prompt (idle): never one at work, waiting on you (a permission,
  a question, a plan), or yet to start a conversation, which may be asking whether to trust
  its folder or to update, where Enter would answer that instead;
- runs in a tmux pane, as the foreground program of that pane's terminal, so the message
  can't reach a shell or another program running there;
- has a pane that isn't scrolled back, where no key has been pressed in the last few
  seconds, and whose cursor's line shows nothing typed and left unsent, so it doesn't land
  in the middle of what someone is writing.

The message is pasted as one piece (bracketed paste) and Enter pressed. It starts with a
line saying who sent it, and a tag the session's transcript must then show, so `send` knows
it arrived and, with `--wait`, which reply answers it. `--queue` waits for the session to be
free first. Unsent text on another line of the prompt box can't be seen: a message would be
added to it.
"""

from __future__ import annotations

import os
import re
import secrets
import shutil
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from caseback import config, events
from caseback.agents.base import MAX_PROMPT_BYTES, clean_prompt, prompt_too_large
from caseback.agents.process import ancestors, in_foreground, pid_alive
from caseback.model import Session, Snapshot, Status, WaitReason
from caseback.ui.text import short_home
from caseback.ui.tmux import SESSION_KEY, Pane, PaneState, Tmux

LoadSnapshot = Callable[[float], Snapshot]
StatusCallback = Callable[[str], None]
PidCheck = Callable[[int], bool]
Ancestors = Callable[[int], list[int]]

SCHEMA_VERSION = 1
DEFAULT_TIMEOUT = 1200.0  # seconds, for --wait and --queue: as `caseback ask --wait`
CONFIRM_SECONDS = 20.0  # how long the session's transcript has to show the message arrived
TYPING_SECONDS = 5.0  # a key pressed this recently in a terminal showing the pane: someone types
LABEL_CHARS = 60
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")  # every control character but \t, \n
ENABLE_HINT = "add this to {path}:\n\n[send]\nenabled = true"
# what an empty prompt box shows left of the cursor: Claude Code's, Codex's, agy's
PROMPT_MARKS = frozenset({"\u276f", "\u203a", ">"})


@dataclass(frozen=True)
class SendResult:
    """Outcome of `caseback send`."""

    status: str  # "sent", "done", "dry_run", "failed", "timed_out"
    exit_code: int
    reason: str
    session: Session | None = None
    pane_id: str = ""
    message_id: str = ""  # the tag the message carries
    sender: str = ""  # key of the session that sent it, if it came from one
    message: str = ""  # what was (or, with --dry-run, would be) typed
    response: str = ""
    matches: tuple[Session, ...] = ()  # when the target named more than one

    def to_dict(self) -> dict[str, Any]:
        s = self.session
        return {
            "schema_version": SCHEMA_VERSION,
            "status": self.status,
            "session_key": s.key if s else None,
            "agent": s.agent if s else None,
            "agent_name": s.agent_name if s else None,
            "title": s.label if s else None,
            "cwd": s.cwd if s else None,
            "pane_id": self.pane_id or None,
            "message_id": self.message_id or None,
            "sender": self.sender or None,
            "reason": self.reason,
            "message": self.message,
            "response": self.response,
            "matches": [_brief(m) for m in self.matches],
        }


@dataclass(frozen=True)
class NotReady:
    """Why a message can't be typed into a session now."""

    reason: str
    can_wait: bool  # it may be ready later: --queue waits for it


def _brief(s: Session) -> dict[str, str]:
    return {"session_key": s.key, "agent": s.agent, "title": s.label, "cwd": s.cwd}


def clean_message(text: str) -> str:
    """`text` with no control characters but line breaks, which could act as keys (an
    escape could end the paste early), and tabs as spaces (Tab completes in a prompt)."""
    text = clean_prompt(text).replace("\r\n", "\n").replace("\r", "\n")
    return _CONTROL.sub("", text.replace("\t", "    ")).strip()


def named(session: Session, query: str) -> bool:
    """Whether every word of `query` is in the session's title, folder, branch, agent or
    id (case ignored). Not its prompts or what it's doing, as `/` searches: the session
    sending a message has usually just been asked about the one it's for."""
    words = query.lower().split()
    parts = [session.label, session.title, session.name, session.cwd, session.agent]
    parts += [session.agent_name, session.key]
    if session.activity is not None:
        parts.append(session.activity.git_branch)
    haystack = " ".join(parts).lower()
    return bool(words) and all(w in haystack for w in words)


def find(sessions: Sequence[Session], target: str, *, sender: Session | None) -> list[Session]:
    """The running sessions `target` names: a session key (or the start of one), else
    words as for `named`. Never the session that sends."""
    live = [s for s in sessions if s.alive and (sender is None or s.key != sender.key)]
    target = target.strip()
    if SESSION_KEY.fullmatch(target):
        exact = [s for s in live if s.key == target]
        return exact or [s for s in live if s.key.startswith(target)]
    return [s for s in live if named(s, target)]


def sender_of(
    sessions: Sequence[Session],
    pid: int,
    ancestors_of: Ancestors,
    env_keys: Sequence[str] = (),
) -> Session | None:
    """The running session `pid` was started from (by its shell tool, say), nearest first;
    else the one session `env_keys` name (from the variables agents set in the commands they
    run), if just one of them is running. A variable can be inherited from far away (a tmux
    server started in a session's shell passes that session's to every pane), so the process
    tree comes first."""
    live = [s for s in sessions if s.alive]
    by_pid = {s.pid: s for s in live if s.pid > 0}
    found = next((by_pid[p] for p in ancestors_of(pid) if p in by_pid), None) if pid > 0 else None
    named = [s for s in live if s.key in env_keys]
    return found or (named[0] if len(named) == 1 else None)


def _one_line(text: str, limit: int = LABEL_CHARS) -> str:
    flat = " ".join(_CONTROL.sub("", text).split())
    flat = flat.replace('"', "'").replace("[", "(").replace("]", ")")
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def header(tag: str, sender: Session | None, *, terminal: bool = False) -> str:
    """The line a message starts with: who sent it, and its tag. It starts with `[`, so no
    agent takes the message for a command (`/`, `!`) or its harness's own text (`<`). With
    no session found, it's "a terminal" only when run from one (`terminal`)."""
    if sender is None:
        who = "a terminal" if terminal else "an unknown sender"
        return f"[caseback message {tag} from {who}]"
    who = (
        f'{_one_line(sender.agent_name)} session "{_one_line(sender.label)}" '
        f"({_one_line(sender.key, 200)}) "
        f"in {_one_line(short_home(sender.cwd, str(Path.home())), 120)}"
    )
    return f"[caseback message {tag} from {who}]"


def compose(tag: str, sender: Session | None, body: str, *, terminal: bool = False) -> str:
    """The text typed into the session: the header, then the message (one line if it is)."""
    top = header(tag, sender, terminal=terminal)
    return f"{top}\n\n{body}" if "\n" in body else f"{top} {body}"


def readiness(
    session: Session,
    tmux: Tmux,
    *,
    several_lines: bool,
    now: float,
    in_fg: PidCheck,
) -> tuple[Pane | None, NotReady | None]:
    """The session's pane, and why a message can't be typed into it now (None if it can)."""
    pane, state, problem = _reach(session, tmux)
    if problem is not None or pane is None or state is None:
        return pane, problem or NotReady("it can't be reached", False)
    problem = _status_problem(session) or _input_problem(
        session, tmux, pane, state, several_lines=several_lines, now=now, in_fg=in_fg
    )
    return pane, problem


def _reach(session: Session, tmux: Tmux) -> tuple[Pane | None, PaneState | None, NotReady | None]:
    """The session's tmux pane and its state, or why there's none to type into."""
    if not tmux.running:
        if os.environ.get("TMUX"):  # run from inside tmux, so its server is there
            why = (
                "caseback can't reach tmux from here: a sandbox may be in the way (Codex's "
                "is), so run caseback send outside it"
            )
        else:
            why = "no tmux server is running, so no session can be reached"
        return None, None, NotReady(why, False)
    pane = tmux.panes.get(session.key)
    if pane is None:
        app = session.entrypoint not in ("", "cli")
        where = f" (it runs in {session.entrypoint})" if app else ""
        return (
            None,
            None,
            NotReady(f"it isn't running in tmux{where}, so caseback can't type into it", False),
        )
    state = tmux.pane_state(pane.id)
    if state is None or state.dead or state.tty != pane.tty:
        return pane, None, NotReady(f"its tmux pane {pane.id} has gone", False)
    if state.input_off:
        return pane, state, NotReady(f"input to its tmux pane {pane.id} is turned off", False)
    return pane, state, None


def _status_problem(session: Session) -> NotReady | None:
    """Why the session isn't waiting for its next prompt, if it isn't."""
    name, status = session.agent_name, session.status
    if status in (Status.BUSY, Status.WATCHING):
        return NotReady(f"{name} is working", True)
    if status is Status.WAITING:
        why = session.waiting_for or WaitReason.INPUT
        return NotReady(f"{name} is waiting on you ({why.value})", True)
    if status is Status.NEW:
        return NotReady(
            f"{name} hasn't started a conversation, so caseback can't tell what's on its "
            "screen: it may be asking something first (whether to trust its folder, or to "
            "update)",
            True,
        )
    if status is not Status.IDLE:
        said = _one_line(session.raw_status, 80) or status.value
        return NotReady(f"{name} isn't waiting for a prompt ({said})", False)
    return None


def _input_problem(
    session: Session,
    tmux: Tmux,
    pane: Pane,
    state: PaneState,
    *,
    several_lines: bool,
    now: float,
    in_fg: PidCheck,
) -> NotReady | None:
    """Why what's typed into the pane now wouldn't reach the session's prompt as one piece."""
    name = session.agent_name
    # tmux before 3.7 can't say (None): its paste-buffer -p still marks the paste as one
    # piece if the agent asked for that, as Claude Code, Codex and agy all do
    if several_lines and state.bracketed_paste is False:
        return NotReady(
            f"{name} doesn't take a paste as one piece of text, so a message over several "
            "lines would go line by line: put it on one line",
            False,
        )
    if state.in_mode:
        return NotReady(f"its tmux pane {pane.id} is scrolled back (copy mode)", True)
    if not in_fg(session.pid):
        return NotReady(f"something other than {name} is running in its terminal", True)
    if tmux.typed_in_since(pane.id, now - TYPING_SECONDS):
        return NotReady("someone is typing in its tmux pane", True)
    return _prompt_problem(tmux.before_cursor(pane.id))


def _prompt_problem(left: str | None) -> NotReady | None:
    """Why the session's prompt box doesn't look empty, from what is left of the cursor on
    its line; None if only a prompt's own mark is. Anything else may be text typed and not
    sent, which Enter would send with the message, or another mode of the prompt: Claude
    Code's `!` runs what is typed as a shell command."""
    if left is None:
        return NotReady("caseback can't see its prompt box (the cursor is hidden)", True)
    shown = left.strip()
    if shown in PROMPT_MARKS:
        return None
    if not shown:
        return NotReady("caseback can't see its prompt box (no prompt left of the cursor)", True)
    seen = _one_line(shown, 30)
    return NotReady(f"its prompt box doesn't look empty ({seen!r} is left of the cursor)", True)


def _session(snap: Snapshot, key: str) -> Session | None:
    return next((s for s in snap.sessions if s.key == key and s.alive), None)


def _fresh_reply(session: Session, prompt_at: float) -> str:
    """The session's reply, if it was written after the message (not an earlier one)."""
    a = session.activity
    if a is None or not a.last_response or a.last_response_at < prompt_at:
        return ""
    return a.last_response


def _arrived(session: Session, tag: str, before: float, sent_at: float) -> float:
    """When the session recorded the message as its prompt (when it was sent, if the agent
    doesn't say); 0 if it hasn't yet."""
    a = session.activity
    if a is None or a.last_prompt_at < before or f"caseback message {tag} " not in a.last_prompt:
        return 0.0
    return a.last_prompt_at or sent_at


def _bad_request(target: str, body: str, cfg: config.RoutingConfig) -> str:
    """What's wrong with what `send` was asked, or ""."""
    if not cfg.send_enabled:
        hint = ENABLE_HINT.format(path=config.config_path())
        return f"caseback send is off; to turn it on, {hint}"
    if not body:
        return "the message is empty"
    if prompt_too_large(body):
        return f"the message is too large (limit {MAX_PROMPT_BYTES // 1024} KB)"
    if not target.strip():
        return "say which session: words from its title or folder, or its key"
    return ""


def _target(
    sessions: Sequence[Session], target: str, sender: Session | None
) -> Session | SendResult:
    """The one session `target` names, or why there isn't one."""
    found = find(sessions, target, sender=sender)
    if len(found) == 1:
        return found[0]
    if len(found) > 1:
        return SendResult(
            "failed",
            2,
            f"{target!r} matches {len(found)} sessions: give more words, or its key",
            matches=tuple(found),
        )
    if sender is not None and find([sender], target, sender=None):
        return SendResult("failed", 2, "that's the session this runs in")
    why = f"no running session matches {target!r} (caseback send --list shows them)"
    return SendResult("failed", 1, why)


def send(
    target: str,
    message: str,
    *,
    load: LoadSnapshot,
    cfg: config.RoutingConfig | None = None,
    dry_run: bool = False,
    wait: bool = False,
    queue: bool = False,
    timeout: float | None = None,
    interval: float = 1.0,
    tmux: Tmux | None = None,
    on_status: StatusCallback | None = None,
    my_pid: int = 0,
    env_keys: Sequence[str] = (),
    terminal: bool = False,
    ancestors_of: Ancestors = ancestors,
    in_fg: PidCheck = in_foreground,
    is_alive: PidCheck = pid_alive,
    sleep: Callable[[float], None] = time.sleep,
    which: Callable[[str], str | None] = shutil.which,
) -> SendResult:
    """Type `message` into the running session `target` names; with `wait`, its reply."""
    body = clean_message(message)
    problem = _bad_request(target, body, cfg or config.load_config())
    if problem:
        return SendResult("failed", 2, problem)
    runner = tmux if tmux is not None else (Tmux() if which("tmux") else None)
    if runner is None:
        return SendResult("failed", 1, "caseback send needs tmux")
    started = time.time()
    snap = load(started)
    sender = sender_of(snap.sessions, my_pid, ancestors_of, env_keys)
    found = _target(snap.sessions, target, sender)
    if isinstance(found, SendResult):
        return found
    tag = secrets.token_hex(3)
    delivery = _Delivery(
        key=found.key,
        tag=tag,
        sender=sender.key if sender is not None else "",
        text=compose(tag, sender, body, terminal=terminal),
        several_lines="\n" in body,
        runner=runner,
        load=load,
        deadline=None if timeout is None else started + max(timeout, 0.0),
        interval=max(interval, 0.2),
        on_status=on_status,
        in_fg=in_fg,
        is_alive=is_alive,
        sleep=sleep,
    )
    ready = delivery.until_ready(snap, found, queue=queue and not dry_run)
    if isinstance(ready, SendResult):
        return ready
    session, pane = ready
    if dry_run:
        return delivery.result(
            "dry_run", 0, f"would send to {_name(session)}", session, pane=pane.id
        )
    sent = delivery.type_in(session, pane)
    return delivery.wait_for_reply(sent) if wait and sent.status == "sent" else sent


def _name(session: Session) -> str:
    return f'{session.agent_name} session "{_one_line(session.label)}" ({session.key})'


@dataclass
class _Delivery:
    """One message on its way to one session."""

    key: str
    tag: str
    sender: str
    text: str
    several_lines: bool
    runner: Tmux
    load: LoadSnapshot
    deadline: float | None
    interval: float
    on_status: StatusCallback | None
    in_fg: PidCheck
    is_alive: PidCheck
    sleep: Callable[[float], None]
    prompt_at: float = 0.0  # when the session recorded the message, once it has

    def result(
        self,
        status: str,
        code: int,
        why: str,
        session: Session | None,
        *,
        pane: str = "",
        response: str = "",
    ) -> SendResult:
        return SendResult(
            status, code, why, session, pane, self.tag, self.sender, self.text, response
        )

    def until_ready(
        self, snap: Snapshot, first: Session, *, queue: bool
    ) -> tuple[Session, Pane] | SendResult:
        """The session and its pane once a message can be typed there: now, or with
        `queue`, once it's free (until the deadline)."""
        session, why, where, told = first, "", "", ""
        while True:
            found = _session(snap, self.key)
            if found is None and self._gone(snap, first.pid):
                return self.result("failed", 1, f"{_name(first)} has ended", first)
            if found is not None:
                session = found
                self.runner.refresh(snap.sessions)
                pane, not_ready = readiness(
                    session,
                    self.runner,
                    several_lines=self.several_lines,
                    now=time.time(),
                    in_fg=self.in_fg,
                )
                if not_ready is None and pane is not None:
                    return session, pane
                why = not_ready.reason if not_ready else "it can't be reached"
                where = pane.id if pane else ""
                if not (queue and not_ready and not_ready.can_wait):
                    can_wait = not_ready is not None and not_ready.can_wait
                    more = "; --queue waits until it's free" if can_wait else ""
                    return self.result("failed", 1, f"{why}{more}", session, pane=where)
                if self.on_status is not None and why != told:
                    told = why
                    self.on_status(f"waiting to send: {why}")
            elif not queue:
                return self.result("failed", 1, f"{_name(first)} can't be read now", first)
            # else one scan that missed it while it runs: look again
            self._nap()
            snap = self.load(time.time())
            if self._past_deadline():  # what that look found is too late to act on
                return self._gave_up(why or "it couldn't be read", session, where)

    def _gone(self, snap: Snapshot, pid: int) -> bool:
        """Whether a session this scan didn't find has ended: its process has, or now runs
        another conversation (after `/clear`, say). Otherwise the scan only missed it."""
        return not self.is_alive(pid) or any(
            s.pid == pid and s.key != self.key for s in snap.sessions if s.alive
        )

    def _gave_up(self, why: str, session: Session, where: str) -> SendResult:
        why = f"timed out waiting to send: {why}; nothing was sent"
        return self.result("timed_out", events.TIMED_OUT, why, session, pane=where)

    def _past_deadline(self) -> bool:
        return self.deadline is not None and time.time() >= self.deadline

    def _nap(self) -> None:
        """Sleep an interval, or only until the deadline if that comes first."""
        left = None if self.deadline is None else self.deadline - time.time()
        self.sleep(self.interval if left is None else max(min(self.interval, left), 0.0))

    def type_in(self, session: Session, pane: Pane) -> SendResult:
        """Paste the message into the pane, press Enter, and see the session take it."""
        before = session.activity.last_prompt_at if session.activity else 0.0
        # a space after it, so the cursor isn't left on a word an agent would complete (a
        # `$skill` in Codex, an `@file` in Claude Code), where Enter takes the completion
        if not self.runner.paste(pane.id, self.text + " "):
            return self.result(
                "failed", 1, f"couldn't paste into tmux pane {pane.id}", session, pane=pane.id
            )
        if not self._still_there(session, pane):
            why = (
                f"{session.agent_name} left tmux pane {pane.id} as the message was typed; "
                "Enter wasn't pressed, so the text waits there unsent"
            )
            return self.result("failed", 1, why, session, pane=pane.id)
        if not self.runner.press_enter(pane.id):
            return self.result(
                "failed", 1, f"couldn't press Enter in tmux pane {pane.id}", session, pane=pane.id
            )
        sent_at = time.time()
        confirm_by = sent_at + CONFIRM_SECONDS
        while True:
            self.sleep(min(self.interval, 1.0))
            snap = self.load(time.time())
            current = _session(snap, self.key)
            if current is None and self._gone(snap, session.pid):
                why = f"{_name(session)} ended before taking the message"
                return self.result("failed", 1, why, session, pane=pane.id)
            arrived = _arrived(current, self.tag, before, sent_at) if current else 0.0
            if current is not None and arrived:
                self.prompt_at = arrived
                why = f"sent to {_name(current)} in tmux pane {pane.id}"
                return self.result("sent", 0, why, current, pane=pane.id)
            current = current or session  # a scan that missed it; it's still running
            if time.time() >= confirm_by:
                why = (
                    f"typed the message into tmux pane {pane.id} and pressed Enter, but "
                    f"{session.agent_name} hasn't recorded it: look at the session in caseback"
                )
                return self.result("failed", 1, why, current, pane=pane.id)

    def _still_there(self, session: Session, pane: Pane) -> bool:
        """Whether the session is still what runs in the pane, so Enter goes to it and not
        to whatever took its place (a shell, once the agent has exited)."""
        state = self.runner.pane_state(pane.id)
        return (
            state is not None
            and not state.dead
            and not state.in_mode
            and not state.input_off
            and state.tty == pane.tty
            and self.is_alive(session.pid)
            and self.runner.ttys([session.pid]).get(session.pid) == pane.tty
            and self.in_fg(session.pid)
        )

    def wait_for_reply(self, sent: SendResult) -> SendResult:
        """Wait until the session has answered the message, and give its answer."""
        last = sent.session
        name = last.agent_name if last else "the session"
        prompt_at = self.prompt_at
        saw_busy = looked = False
        told = ""
        # sleeps end at the deadline, so the last look is taken then, and a reply it finds
        # is given rather than thrown away
        while self.deadline is None or time.time() < self.deadline:
            if looked:
                self._nap()
            looked = True
            snap = self.load(time.time())
            current = _session(snap, self.key)
            if current is None and last is not None and not self._gone(snap, last.pid):
                continue  # one scan that missed it, not its end: look again
            if current is None:
                reply = _fresh_reply(last, prompt_at) if last else ""
                if reply:
                    return self.result(
                        "done",
                        0,
                        f"{name} replied, then ended",
                        last,
                        pane=sent.pane_id,
                        response=reply,
                    )
                return self.result(
                    "failed", 1, f"{name} ended before replying", last, pane=sent.pane_id
                )
            last = current
            if current.status in (Status.BUSY, Status.WATCHING):
                saw_busy = True
            elif current.status is Status.WAITING and current.waiting_for is not WaitReason.PLAN:
                why = (current.waiting_for or WaitReason.INPUT).value
                if self.on_status is not None and why != told:
                    told = why
                    self.on_status(f"{name} is waiting on you ({why}) in tmux pane {sent.pane_id}")
            elif _turn_over(current, prompt_at, saw_busy):
                return self._answer(sent, current, prompt_at)
        why = f"timed out waiting for a reply; {name} goes on in tmux pane {sent.pane_id}"
        return self.result("timed_out", events.TIMED_OUT, why, last, pane=sent.pane_id)

    def _answer(self, sent: SendResult, session: Session, prompt_at: float) -> SendResult:
        reply = _fresh_reply(session, prompt_at)
        if reply:
            return self.result("done", 0, sent.reason, session, pane=sent.pane_id, response=reply)
        err = session.activity.last_error if session.activity else ""
        name = session.agent_name
        why = f"{name}: {err}" if err else f"{name} finished its turn without a reply"
        return self.result("failed", 1, why, session, pane=sent.pane_id)


def _turn_over(session: Session, prompt_at: float, saw_busy: bool) -> bool:
    """Whether the session has finished the turn the message started: idle again, or
    stopped for its plan to be approved (the plan is its reply)."""
    reply = bool(_fresh_reply(session, prompt_at))
    if session.status is Status.WAITING:
        return session.waiting_for is WaitReason.PLAN and reply
    a = session.activity
    ended = a is not None and a.last_turn_end >= prompt_at
    return session.status is Status.IDLE and (saw_busy or reply or ended)


def listing(
    sessions: Sequence[Session],
    query: str,
    tmux: Tmux,
    *,
    sender: Session | None,
    in_fg: PidCheck = in_foreground,
) -> list[dict[str, Any]]:
    """Every running session `query` names (all, without one), and whether a message can be
    sent to it now, for `caseback send --list`."""
    tmux.refresh(sessions)
    rows = []
    now = time.time()
    for s in sessions:
        if not s.alive or (sender is not None and s.key == sender.key):
            continue
        if query.strip() and not find([s], query, sender=None):
            continue
        pane, not_ready = readiness(s, tmux, several_lines=False, now=now, in_fg=in_fg)
        rows.append(
            {
                **_brief(s),
                "status": s.status.value,
                "pane_id": pane.id if pane else None,
                "ready": not_ready is None,
                "reason": not_ready.reason if not_ready else "",
            }
        )
    return rows
