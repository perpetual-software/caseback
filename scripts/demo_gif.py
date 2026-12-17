"""Record the README demo (docs/demo.gif): caseback in tmux, with sessions opening beside it.

The left pane is drawn by the real `LiveView` on the demo sessions, fed scripted key
presses, so it shows exactly what caseback does. The rest is a mock-up of the tmux window
around it: the session pane on the right (made-up agent output) and tmux's status bar.
Nothing touches real sessions or a real tmux. Needs Google Chrome to turn frames into
images (set CHROME to its path if it isn't the macOS default):

    uv run python scripts/demo_gif.py
"""

from __future__ import annotations

import io
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Callable, Iterable
from contextlib import redirect_stdout
from dataclasses import dataclass, field, replace
from pathlib import Path

from PIL import Image
from rich.console import Console
from rich.text import Text

from caseback.agents.claude.agent import MODEL_ALIASES
from caseback.collect import gather
from caseback.config import ProviderConfig, RoutingConfig, TeamsConfig
from caseback.demo import (
    AGENT_ID,
    AGENT_NAME,
    CODEX_ID,
    CODEX_NAME,
    PEER_ID,
    PEER_NAME,
    demo_agents,
    usage_report,
)
from caseback.launch import Launcher
from caseback.model import Activity, ModelOption, Session, Snapshot, Status
from caseback.tasks import Attempt, Task
from caseback.ui import live
from caseback.ui.live import LiveView
from caseback.ui.text import Painter, width
from caseback.ui.tmux import Pane, Tmux

sys.path.insert(0, str(Path(__file__).parent))
from screenshot import THEME, team_screen  # same colours as the static screenshot

COLS, ROWS = 160, 40  # the whole terminal; tmux's status bar takes the last row
BILLING_PID = 41750  # the session the demo starts
REVIEW_PID = 41802  # the second opinion it asks for, from the other agent
LEFT = 80  # caseback's pane once a session is beside it; the divider, then the session
FRAME_MS = 220
OUT = Path(__file__).resolve().parent.parent / "docs" / "demo.gif"
CHROME = os.environ.get("CHROME", "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
BATCH = 8  # frames per Chrome screenshot (a tall page, cut up afterwards)
FOLDERS = ("billing", "docs", "infra", "ledger", "payments-api", "search", "storefront")


def rgb(r: int, g: int, b: int) -> str:
    return f"\x1b[38;2;{r};{g};{b}m"


RESET = "\x1b[0m"
DIM, TEXT, BRIGHT = rgb(107, 114, 128), rgb(209, 213, 219), "\x1b[1m" + rgb(255, 255, 255)
GREEN, YELLOW = rgb(102, 187, 106), rgb(255, 202, 40)
CYAN, VIOLET = rgb(38, 198, 218), rgb(129, 140, 248)
SPIN = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"


# ── the session pane: a made-up agent at work ────────────────────────────────
def ledger(approved: bool, tick: int) -> list[str]:
    lines = [
        f" {DIM}~/src/ledger",
        "",
        f" {BRIGHT}› Find the flaky integration test",
        "",
        f" {GREEN}●{TEXT} Read tests/integration/test_settle.py",
        f" {GREEN}●{TEXT} Ran pytest tests/integration --count 20  {DIM}3 of 20 failed",
        f" {GREEN}●{TEXT} Read ledger/settle.py",
        "",
        f"   {TEXT}The test reads the balance before the settlement worker",
        f"   {TEXT}commits. Under load the commit lands about 40 ms late.",
        "",
        f" {VIOLET}┌ Plan ─────────────────────────────────────────────┐",
        f" {VIOLET}│{TEXT} 1. Wait for the worker's settled event, not 50 ms {VIOLET}│",
        f" {VIOLET}│{TEXT} 2. Add a test that delays the commit on purpose   {VIOLET}│",
        f" {VIOLET}│{TEXT} 3. Run the suite 50 times to confirm              {VIOLET}│",
        f" {VIOLET}└───────────────────────────────────────────────────┘",
    ]
    if not approved:
        return [*lines, f" {YELLOW}Approve this plan?{TEXT}  y yes   n keep planning"]
    return [
        *lines,
        f" {BRIGHT}› y",
        "",
        f" {GREEN}●{TEXT} Edit tests/integration/test_settle.py  {DIM}+6 -2",
        f" {GREEN}●{TEXT} Edit tests/integration/test_slow_commit.py  {DIM}new",
        f" {CYAN}{SPIN[tick % len(SPIN)]}{TEXT} Running pytest tests/integration --count 50 …",
    ]


def review(tick: int) -> list[str]:
    lines = [
        f" {DIM}~/src/docs  {VIOLET}sandbox: read-only",
        "",
        f" {BRIGHT}› Give a second opinion on Write the v2 upgrade guide: Drafted the v2",
        f" {BRIGHT}  upgrade guide with an example for each of the 7 breaking changes.",
        f" {BRIGHT}  Next: check the config migration table with the API team.",
        "",
        f" {GREEN}●{TEXT} Ran cat guides/upgrade-v2.md",
        f" {GREEN}●{TEXT} Ran git diff main -- CHANGELOG.md",
        f" {GREEN}●{TEXT} Ran rg -n Client.charge guides src",
    ]
    if tick % 40 < 20:
        return [
            *lines,
            f" {CYAN}{SPIN[tick % len(SPIN)]}{TEXT} Checking each step against the v2 API …",
        ]
    return [
        *lines,
        "",
        f"   {TEXT}Two things to fix before this ships:",
        f"   {TEXT}1. Step 3 renames `Client.charge`, but the example still calls it.",
        f"   {TEXT}2. The guide skips the webhook signature change in 2.0.1.",
    ]


def billing(typed: str, tick: int) -> list[str]:
    cursor = "▏" if tick % 4 < 2 else " "
    return [
        f" {DIM}~/src/billing",
        "",
        f" {TEXT}New session. What should we work on?",
        "",
        f" {BRIGHT}› {typed}{cursor}",
    ]


# ── the script ───────────────────────────────────────────────────────────────
@dataclass
class Scene:
    """The demo's world: what is beside caseback, and what has happened."""

    beside: Callable[[int], list[str]] | None = None
    approved: bool = False
    started: bool = False
    reviewing: bool = False
    began: dict[int, float] = field(default_factory=dict)  # pid -> when the scene started it
    closed: set[str] = field(default_factory=set)
    focus_right: bool = False


Action = Callable[[Scene, LiveView], None]


def open_ledger(scene: Scene, view: LiveView) -> None:
    view.jump_to = None  # caseback asks tmux to put it beside; here the scene does
    view.away = "you"
    _put_beside(view, next(s.pid for s in view.sessions if s.key == view.selected))
    scene.focus_right = True
    scene.beside = lambda tick: ledger(scene.approved, tick)


def _put_beside(view: LiveView, pid: int) -> None:
    assert isinstance(view.tmux, _Tmux)
    view.tmux.beside_pid = pid


def approve(scene: Scene, view: LiveView) -> None:
    scene.approved = True


def come_back(scene: Scene, view: LiveView) -> None:
    scene.focus_right = False
    press(view, "focus")  # what tmux tells caseback as you come back


def start_billing(scene: Scene, view: LiveView) -> None:
    assert view.start_with
    assert view.start_with.agent == AGENT_ID
    view.start_with = None  # tmux would start it beside caseback; here the scene does
    view.away = "you"
    _put_beside(view, BILLING_PID)
    scene.started, scene.focus_right = True, True
    words = "Add PDF export to invoices"
    drawn = [0]

    def pane(tick: int) -> list[str]:
        drawn[0] += 1
        return billing(words[: max(drawn[0] - 4, 0)], tick)

    scene.beside = pane


def start_review(scene: Scene, view: LiveView) -> None:
    assert view.start_with is not None  # the H box routed it, as it would for real
    view.start_with = None  # tmux would start it beside caseback; here the scene does
    view.away = "you"
    _put_beside(view, REVIEW_PID)
    scene.reviewing, scene.focus_right = True, True
    scene.beside = review


def back_to(label: str) -> Action:
    def go(scene: Scene, view: LiveView) -> None:
        come_back(scene, view)
        press(view, "g")  # from the top
        for _ in range(8):
            current = next((s for s in view.sessions if s.key == view.selected), None)
            if current is not None and current.label == label:
                return
            press(view, "j")

    return go


# (a key for caseback, or what you do outside it; the caption; frames to hold).
# A caption of None leaves caseback's own messages showing.
SCRIPT: list[tuple[str | Action, str | None, int]] = [
    ("", "", 6),
    ("", "Claude Code, Codex and Antigravity in one view: two need you, longest wait first", 14),
    ("\r", "", 1),
    (open_ledger, "⏎ · the session opens beside caseback, and you're in it", 12),
    (approve, "answer it there: approve the plan", 14),
    (come_back, "Ctrl-\\ · back to caseback, with that session still selected", 16),
    ("U", "U · see local usage trends and estimates from completed turns", 18),
    ("\x1b", "Esc · back to sessions", 3),
    ("a", "a · ask another agent to work in this repository", 5),
    *[(k, "a · ask another agent to work in this repository", 1) for k in "Add refund tests"],
    ("\x07", "Ctrl-G · give this task its own Git worktree and branch", 18),
    ("\x1b", "Esc · cancel the preview without creating a worktree", 6),
    ("n", "n · start a session: browse folders from where caseback started", 12),
    ("b", "type to narrow the folders", 2),
    ("i", "type to narrow the folders", 8),
    ("\r", "⏎ · choose Auto or a specific provider", 9),
    ("\r", "Auto · compare plans, preferred models and usage before starting", 17),
    ("\t", "Tab · change the role, or use ↑↓ to override the pick", 12),
    ("\x14", "Ctrl-T · switch strategy to prioritise your preferred provider", 12),
    ("\x05", "Ctrl-E · preview the Lead and available teammates", 18),
    ("\x1b", "Esc · back to manual selection", 4),
    ("down", "↓ · choose Claude Code", 5),
    ("\r", "⏎ · then pick a model, or keep the agent's default", 8),
    *[(k, "type to narrow the models", 2) for k in "son"],
    ("", "type to narrow the models", 6),
    ("\r", "⏎ · and give it a name, if you like", 4),
    *[(k, "⏎ · and give it a name, if you like", 1) for k in "pdf invoices"],
    ("", "⏎ · and give it a name, if you like", 6),
    ("\r", "⏎ · it starts beside caseback", 1),
    (start_billing, "⏎ · it starts beside caseback", 24),
    (back_to("Write the v2 upgrade guide"), "Ctrl-\\ · back, and select a finished session", 8),
    ("m", "m · message this session directly", 6),
    *[(k, "m · ask a session that already has the context", 1) for k in "Check the upgrade steps"],
    ("", "Enter sends to this session, Esc cancels", 12),
    ("\x1b", "Esc · cancel the message", 4),
    ("H", "H · a second opinion from another provider: the one with most usage left", 20),
    ("\r", "⏎ · it starts beside caseback, read-only", 1),
    (start_review, "⏎ · it starts beside caseback, read-only", 26),
    (come_back, "Ctrl-\\ · back: the reviewer's card says whose it is", 20),
    ("", "", 6),
]


# ── recording ────────────────────────────────────────────────────────────────
class _Clock:
    """Recording time: one frame every FRAME_MS, however long rendering takes."""

    def __init__(self, start: float) -> None:
        self.now = start

    def time(self) -> float:
        return self.now


class _Tmux(Tmux):
    """tmux as caseback sees it in the demo: every session has a pane to jump to, and the
    review `H` starts is tagged with the session it's for."""

    def __init__(self) -> None:
        super().__init__(run=lambda args: "", ttys=lambda pids: {}, tty=None)
        self.beside_pid = 0  # the session the scene has put beside caseback

    def refresh(self, sessions: Iterable[Session]) -> None:
        self.running = True
        live = [s for s in sessions if s.alive]
        self.panes = {s.key: Pane(f"%{i}", "$0", f"@{i}", "") for i, s in enumerate(live, 1)}
        beside = (self.panes[s.key].id for s in live if s.pid == self.beside_pid)
        self.staged = next(beside, None)
        docs = next((s.key for s in live if s.title == "Write the v2 upgrade guide"), "")
        self.links = {s.key: (docs, "review") for s in live if s.pid == REVIEW_PID and docs}


class _Starter:
    """The agent the folder picker offers to start (never run), asking for a model and a
    name as Claude Code does."""

    id, name, env = "demo", "Claude Code (demo)", ()
    chooses_model = names_sessions = accepts_prompt = True

    def start_command(self, cwd: str) -> list[str]:
        return ["claude"]

    def start_with(
        self,
        cwd: str,
        *,
        model: str = "",
        name: str = "",
        prompt: str = "",
        read_only: bool = False,
    ) -> list[str]:
        return ["claude"]

    def models(self) -> list[ModelOption]:
        return list(MODEL_ALIASES)

    def recent(self, limit: int) -> list[object]:
        return []


class _Reviewer:
    """One of the demo's other agents, which `H` can route to: it takes a prompt and starts
    read-only (never run)."""

    chooses_model = True
    names_sessions = False
    accepts_prompt = supports_read_only = True
    env = ()

    def __init__(self, agent_id: str, name: str, command: list[str], read_only: str) -> None:
        self.id, self.name = agent_id, name
        self.command, self.read_only = command, read_only

    def start_command(self, cwd: str) -> list[str]:
        return self.command[:1]

    def start_with(
        self,
        cwd: str,
        *,
        model: str = "",
        name: str = "",
        prompt: str = "",
        read_only: bool = False,
    ) -> list[str]:
        return [*self.command, *([self.read_only] if read_only else []), "--", prompt]

    def recent(self, limit: int) -> list[object]:
        return []


# agy first, so Codex has to win on the usage it has left, not on its place in the order
REVIEWERS = (
    _Reviewer(PEER_ID, PEER_NAME, ["agy", "-i"], "--mode=plan"),
    _Reviewer(CODEX_ID, CODEX_NAME, ["codex"], "--sandbox=read-only"),
)


_last: dict[int, tuple[object, int]] = {}  # the view's last frame, for its key handler


def press(view: LiveView, key: str) -> None:
    frame, page = _last[id(view)]
    view.handle(key, frame, page)  # type: ignore[arg-type]


def world(scene: Scene, snap: Snapshot, now: float) -> Snapshot:
    """The demo sessions, changed by what has happened in the scene."""
    if scene.started:
        scene.began.setdefault(BILLING_PID, now)
    if scene.reviewing:
        scene.began.setdefault(REVIEW_PID, now)
    sessions: list[Session] = []
    for s in snap.sessions:
        if s.label in scene.closed:
            continue
        approved = s.title == "Find the flaky integration test" and scene.approved
        busy = replace(s, status=Status.BUSY, raw_status="busy", waiting_for=None)
        sessions.append(busy if approved else s)
    new = next(s for s in snap.sessions if s.status is Status.NEW)  # the demo's agy session
    if scene.started:  # by _Starter: a Claude Code session
        cwd = str(Path(new.cwd).parent / "billing")
        sessions.append(
            replace(
                new,
                agent=AGENT_ID,
                agent_name=AGENT_NAME,
                session_id="",
                pid=BILLING_PID,
                cwd=cwd,
                name="billing",
                started_at=scene.began[BILLING_PID],
            )
        )
    if scene.reviewing:
        sessions.append(
            replace(
                new,
                agent=CODEX_ID,
                agent_name=CODEX_NAME,
                session_id="019a3c71-demo-0008",
                pid=REVIEW_PID,
                cwd=str(Path(new.cwd).parent / "docs"),
                status=Status.BUSY,
                raw_status="working",
                started_at=scene.began[REVIEW_PID],
                status_since=scene.began[REVIEW_PID],
                title="Second opinion on Write the v2 upgrade guide",
                read_only=True,
                activity=Activity(
                    model="gpt-6.2-sol",
                    context_tokens=31_000,
                    peak_context_tokens=31_000,
                    context_window=400_000,
                    last_prompt="Give a second opinion on Write the v2 upgrade guide: Drafted "
                    "the v2 upgrade guide with an example for each of the 7 breaking changes.",
                    last_prompt_at=scene.began[REVIEW_PID],
                    last_action="shell: rg -n Client.charge guides src",
                    tools=Counter({"shell": 3}),
                ),
            )
        )
    return replace(snap, sessions=sessions)


def frames(tree: Path) -> list[str]:
    now = time.time()
    clock = _Clock(now)
    live.time = clock  # type: ignore[assignment,attr-defined]  # the view reads this clock
    original = os.environ.copy()
    os.environ["XDG_CACHE_HOME"] = str(tree / ".cache")
    os.environ["XDG_CONFIG_HOME"] = str(tree / ".config")
    os.environ["HOME"] = str(tree)  # the demo's folders exist here, for H; shown as ~/src/...
    agents = demo_agents(home=str(Path.home()), started=now - 1)
    scene = Scene()
    size = [COLS]
    shutil.get_terminal_size = lambda fallback=(0, 0): os.terminal_size((size[0] + 1, ROWS - 1))
    shutil.which = lambda program, *a, **k: f"/usr/local/bin/{program}"  # type: ignore[assignment]  # for routing
    closed: list[str] = []

    def close(session: Session) -> str | None:
        closed.append(session.label)
        return None

    view = LiveView(
        lambda t: world(scene, gather(agents, t), t),
        Painter(color=True, truecolor=True),
        interval=1.0,
        bell=False,
        context_window=0,
        tmux=_Tmux(),
        launcher=Launcher([_Starter(), *REVIEWERS], home=str(tree), here=str(tree / "src")),  # type: ignore[list-item]
        usage_report=usage_report,
        routing_config=RoutingConfig(
            send_enabled=True,
            teams=TeamsConfig(enabled=True),
            providers={
                AGENT_ID: ProviderConfig(model="sonnet"),
                PEER_ID: ProviderConfig(model="gemini-3.1-pro"),
                CODEX_ID: ProviderConfig(model="gpt-6.2-sol"),
            },
        ),
        close=close,
    )
    # The recording has simulated panes. Never probe a real terminal or deliver.
    view.messages.readiness = lambda snap, target, tmux: (  # type: ignore[method-assign]
        "" if target.status is Status.IDLE else "busy"
    )
    view.messages.submit = lambda *args: None  # type: ignore[method-assign]
    out, tick = [], 0
    view.refresh(now)

    def draw() -> list[str]:
        buf = io.StringIO()
        with redirect_stdout(buf):
            _last[id(view)] = view.draw(tick)
        ansi = re.sub(r"\x1b\[(H|K|J)", "", buf.getvalue())
        return ansi.split("\n")[: ROWS - 1]

    draw()
    for action, caption, hold in SCRIPT:
        if callable(action):
            action(scene, view)
        elif action:
            press(view, action)
        for i in range(hold):
            clock.now = now + tick * FRAME_MS / 1000
            if i % 4 == 0:
                scene.closed.update(closed)  # its process has ended: gone at this refresh
                view.refresh(clock.now)
            if caption is not None:
                view.flash, view.flash_until = caption, (clock.now + 60 if caption else 0)
            size[0] = LEFT - 1 if scene.beside else COLS
            out.append(compose(draw(), scene, tick))
            tick += 1
    out.extend([compose(team_screen(COLS), Scene(), tick)] * 20)
    # The same fictional ledger project, with one retry in progress and a dependency.
    view.board_folder = "/home/dev/src/ledger"
    view.board_rows = [
        Task(
            1,
            "Trace the duplicate refund",
            "explore",
            True,
            False,
            False,
            attempts=[Attempt("a" * 32, "explorer-1", "done", now)],
        ),
        Task(
            2,
            "Make refund retries safe",
            "code",
            False,
            True,
            False,
            after=[1],
            attempts=[Attempt("a" * 32, "developer-1", "done", now)],
        ),
        Task(
            3,
            "Check concurrent refund requests",
            "review",
            True,
            False,
            False,
            after=[2],
            attempts=[
                Attempt("a" * 32, "reviewer-1", "failed", now),
                Attempt("a" * 32, "reviewer-2", "running", now),
            ],
        ),
        Task(4, "Document the retry policy", "code", False, True, False, after=[2]),
        Task(
            5,
            "Check the release notes",
            "review",
            True,
            False,
            False,
            after=[3, 4],
            blocked_by=[3, 4],
        ),
    ]
    board = view.board_lines(COLS, ROWS - 2)
    board += ["", CYAN + " B · see progress, retries and dependencies across sessions" + RESET]
    out.extend([compose(team_screen(COLS, board), Scene(), tick)] * 18)
    for key in ("HOME", "XDG_CACHE_HOME", "XDG_CONFIG_HOME"):
        if key in original:
            os.environ[key] = original[key]
        else:
            os.environ.pop(key, None)
    for frame in out:
        plain = re.sub(r"\x1b\[[0-9;]*m", "", frame)
        if any(path in plain for path in (str(tree), original["HOME"], "/Users/", "/private/var/")):
            raise ValueError("Local path in demo frame")
    return out


def fit(line: str, cols: int) -> str:
    """Pad or cut an ANSI line to `cols` visible cells."""
    plain = re.sub(r"\x1b\[[0-9;]*m", "", line)
    if width(plain) <= cols:
        return line + RESET + " " * (cols - width(plain))
    out, seen = "", 0
    for part in re.split(r"(\x1b\[[0-9;]*m)", line):
        if part.startswith("\x1b["):
            out += part
            continue
        for ch in part:
            if seen + width(ch) > cols:
                return out + RESET
            out += ch
            seen += width(ch)
    return out + RESET


def compose(left: list[str], scene: Scene, tick: int) -> str:
    rows = ROWS - 1
    left = left + [""] * (rows - len(left))
    if scene.beside is None:
        body = [fit(line, COLS) for line in left]
    else:
        right = scene.beside(tick)
        right = right + [""] * (rows - len(right))
        edge = GREEN if scene.focus_right else DIM  # tmux marks the active pane's border
        body = [
            fit(a, LEFT - 1) + edge + "│" + RESET + fit(TEXT + b, COLS - LEFT)
            for a, b in zip(left, right, strict=False)
        ]
    status = "[demo] 0:caseback*  1:payments-api  2:storefront  3:search"
    clock = '"dev-laptop" 14:32 '
    gap = " " * (COLS - len(status) - len(clock))
    bar = "\x1b[48;2;102;187;106m\x1b[38;2;17;24;39m" + status + gap + clock + RESET
    return "\n".join([*body, bar])


def to_svg(ansi: str, path: Path) -> tuple[int, int]:
    console = Console(
        file=io.StringIO(),
        record=True,
        width=COLS,
        force_terminal=True,
        color_system="truecolor",
    )
    console.print(Text.from_ansi(ansi), crop=True, soft_wrap=False)
    console.save_svg(str(path), title="caseback", theme=THEME)
    w, h = re.search(r'viewBox="0 0 ([\d.]+) ([\d.]+)"', path.read_text()).groups()  # type: ignore[union-attr]
    return round(float(w)), round(float(h))


def main() -> int:
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        tree = work / "home"
        for name in FOLDERS:
            (tree / "src" / name).mkdir(parents=True)
        ansi_frames = frames(tree)
        images: list[Image.Image] = []
        size = (0, 0)
        svgs = []
        for i, ansi in enumerate(ansi_frames):
            svg = work / f"f{i:03}.svg"
            size = to_svg(ansi, svg)
            svgs.append(svg)
        w, h = size
        for start in range(0, len(svgs), BATCH):
            batch = svgs[start : start + BATCH]
            page = work / f"batch{start}.html"
            tags = "".join(f'<img src="{s.name}" width="{w}" height="{h}">' for s in batch)
            page.write_text(
                "<!doctype html><style>body{margin:0;background:#111827}"
                f"img{{display:block}}</style>{tags}"
            )
            png = work / f"batch{start}.png"
            # A previous Chrome process can hold its profile lock briefly after exit.
            profile = work / f"profile{start}"
            subprocess.run(
                [CHROME, "--headless", "--disable-gpu", "--hide-scrollbars",
                 "--force-device-scale-factor=1", f"--user-data-dir={profile}",
                 f"--window-size={w},{h * len(batch)}", "--allow-file-access-from-files",
                 f"--screenshot={png}", f"file://{page}"],
                check=True, capture_output=True,
            )  # fmt: skip
            with Image.open(png) as tall:
                for j in range(len(batch)):
                    images.append(tall.crop((0, j * h, w, (j + 1) * h)).convert("RGB"))

    palette = images[0].quantize(colors=255, method=Image.Quantize.MEDIANCUT)
    gif = [im.quantize(palette=palette, dither=Image.Dither.NONE) for im in images]
    gif[0].save(OUT, save_all=True, append_images=gif[1:], duration=FRAME_MS, loop=0, optimize=True)
    print(f"wrote {OUT.name}: {len(gif)} frames, {OUT.stat().st_size // 1024} KB")
    return 0


if __name__ == "__main__":
    sys.exit(main())
