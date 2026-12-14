"""Made-up sessions for `caseback --demo`, the README screenshot and the snapshot tests.

The demo is an ordinary agent adapter, so it goes through the same path as a
real agent. Nothing here touches the disk, so the demo is safe to record and share.
"""

from __future__ import annotations

from collections import Counter

from caseback import learning, usage
from caseback.agents.base import Agent, AgentOptions
from caseback.model import (
    Activity,
    Event,
    LimitWindow,
    Session,
    Status,
    SubAgent,
    Tokens,
    UsageLimits,
    WaitReason,
)

AGENT_ID = "demo"
AGENT_NAME = "Claude Code (demo)"
PEER_ID = "demo-agy"
PEER_NAME = "Antigravity CLI (demo)"
CODEX_ID = "demo-codex"
CODEX_NAME = "Codex CLI (demo)"
DOCS_FINISH_AFTER = 6.0  # seconds into the demo when the docs session finishes its turn

_BUSY_STEPS = (  # what the docs session does while it works
    "Read: CHANGELOG.md",
    "Edit: guides/upgrade-v2.md",
    "Grep: BREAKING",
    "Read: src/config/schema.py",
    "Edit: guides/upgrade-v2.md",
)


def _activity(
    now: float,
    *,
    model: str,
    branch: str,
    context: int,
    peak: int,
    window: int = 0,  # 0: unknown, as Claude Code and agy leave it
    tools: dict[str, int],
    errors: int,
    files: list[str],
    turns: list[int],
    prompt: str,
    prompt_ago: float,
    action: str,
    out: int,
    cache_read: int,
    cache_write: int,
    busy_minutes: tuple[int, ...],
) -> Activity:
    a = Activity(
        model=model.removeprefix("claude-"),
        model_id=model,
        permission_mode="acceptEdits",
        git_branch=branch,
        context_tokens=context,
        peak_context_tokens=peak,
        context_window=window,
        tokens=Tokens(input=1_200, output=out, cache_read=cache_read, cache_write=cache_write),
        tools=Counter(tools),
        errors=errors,
        files={f: now - 60 * i for i, f in enumerate(reversed(files))},
        turn_durations_ms=turns,
        last_prompt=prompt,
        last_prompt_at=now - prompt_ago,
        last_action=action,
    )
    minute = int(now // 60)
    for back, calls in enumerate(busy_minutes):
        if calls:
            a.tool_calls_per_minute[minute - back] = calls
    a.recent.extend(
        [
            Event(now - prompt_ago, "prompt", prompt),
            Event(now - prompt_ago + 4, "said", "I'll start by reading the code involved."),
            Event(now - prompt_ago + 9, "tool", action),
        ]
    )
    return a


def sessions(now: float, home: str, started: float | None = None, tick: int = 0) -> list[Session]:
    """Six sessions that show off every state. `started` anchors the timers in live mode.

    The docs session finishes its turn `DOCS_FINISH_AFTER` seconds in, so the
    live demo shows a session turning done.
    """
    t0 = started or now
    src = f"{home}/src"

    plan = Session(
        agent=AGENT_ID, agent_name=AGENT_NAME,
        session_id="c27e88b1-demo-0001", pid=41502, cwd=f"{src}/ledger",
        status=Status.WAITING, raw_status="waiting", alive=True,
        started_at=t0 - 19 * 60, status_since=t0 - 4 * 60 - 10,
        title="Find the flaky integration test", waiting_for=WaitReason.PLAN,
    )  # fmt: skip
    plan.activity = _activity(
        t0, model="claude-sonnet-5-5", branch="main", context=61_000, peak=61_000,
        tools={"Bash": 22, "Read": 17, "Grep": 6}, errors=5, files=[],
        turns=[52_000], prompt="tests/integration/test_settlement.py fails about one run in ten. "
        "Find out why", prompt_ago=8 * 60 + 40,
        action="Bash: pytest tests/integration/test_settlement.py -x --count 20",
        out=38_000, cache_read=2_100_000, cache_write=150_000,
        busy_minutes=(0, 0, 0, 0, 4, 6, 3, 5, 2, 1),
    )  # fmt: skip
    # Claude Code records a plan before asking, so its title can be shown
    plan.activity.waiting_on = "Fix the race between settlement and the test clock"

    permission = Session(
        agent=AGENT_ID, agent_name=AGENT_NAME,
        session_id="5f0c2a7e-demo-0002", pid=41207, cwd=f"{src}/payments-api",
        status=Status.WAITING, raw_status="waiting", alive=True,
        started_at=t0 - 2 * 3600 - 840, status_since=t0 - 75,
        title="Add rate limiting to the public API", waiting_for=WaitReason.PERMISSION,
    )  # fmt: skip
    permission.activity = _activity(
        t0, model="claude-opus-5-5", branch="feat/rate-limits", context=148_000, peak=152_000,
        tools={"Read": 61, "Edit": 24, "Bash": 19, "Grep": 12, "Write": 3}, errors=2,
        files=["src/middleware/ratelimit.py", "tests/test_ratelimit.py", "src/settings.py"],
        turns=[48_000, 95_000, 131_000], prompt="Add per-key rate limiting to the public API, "
        "with tests, and roll it out to staging", prompt_ago=11 * 60 + 75,
        action="Edit: src/settings.py", out=212_000, cache_read=18_400_000,
        cache_write=640_000, busy_minutes=(0, 0, 3, 6, 4, 8, 5, 2, 7, 9, 4, 3, 1),
    )  # fmt: skip
    # the call it wants to make isn't recorded until it is answered

    finished = now >= t0 + DOCS_FINISH_AFTER
    docs = Session(
        agent=AGENT_ID, agent_name=AGENT_NAME,
        session_id="e4a6f019-demo-0003", pid=40991, cwd=f"{src}/docs",
        status=Status.IDLE if finished else Status.BUSY,
        raw_status="idle" if finished else "busy", alive=True,
        started_at=t0 - 5 * 3600,
        status_since=t0 + DOCS_FINISH_AFTER if finished else t0 - 4 * 60 - 30,
        title="Write the v2 upgrade guide",
    )  # fmt: skip
    docs.activity = _activity(
        t0, model="claude-opus-5-5", branch="docs/v2-upgrade", context=96_000, peak=120_000,
        tools={"Read": 40, "Write": 6, "Edit": 15, "WebFetch": 4}, errors=0,
        files=["guides/upgrade-v2.md", "guides/index.md"], turns=[80_000, 66_000, 142_000],
        prompt="Turn the v2 changelog into an upgrade guide with a before/after example for "
        "each breaking change", prompt_ago=4 * 60 + 30,
        action=_BUSY_STEPS[(tick // 25) % len(_BUSY_STEPS)], out=74_000,
        cache_read=5_300_000, cache_write=410_000, busy_minutes=(3, 5, 4, 2, 6),
    )  # fmt: skip
    if finished:
        a = docs.activity
        a.last_action = "said: The guide is ready for review in guides/upgrade-v2.md."
        a.turn_durations_ms.append(int((4 * 60 + 30 + DOCS_FINISH_AFTER) * 1000))
        a.last_turn_end = a.recap_at = t0 + DOCS_FINISH_AFTER
        a.recap = (
            "Drafted the v2 upgrade guide with an example for each of the 7 breaking changes. "
            "Next: check the config migration table with the API team."
        )

    background = Session(
        agent=AGENT_ID, agent_name=AGENT_NAME,
        session_id="9b31d4c0-demo-0004", pid=41388, cwd=f"{src}/storefront",
        status=Status.BUSY, raw_status="idle", alive=True,
        started_at=t0 - 47 * 60, status_since=t0 - 2 * 60 - 12,
        title="Move checkout to the new pricing service",
    )  # fmt: skip
    background.activity = _activity(
        t0, model="claude-opus-5-5", branch="pricing-v2", context=412_000, peak=430_000,
        tools={"Read": 88, "Edit": 41, "Bash": 33, "Agent": 4, "Grep": 27, "Glob": 9}, errors=0,
        files=["src/pricing/client.ts", "src/checkout/cart.ts", "src/checkout/summary.tsx",
               "src/checkout/cart.test.ts"],
        turns=[210_000, 184_000], prompt="Switch checkout over to the pricing service and keep "
        "the old discount rules behind a flag", prompt_ago=6 * 60 + 12,
        action="Agent: Check every page that still uses the old discount rules",
        out=156_000, cache_read=9_700_000,
        cache_write=880_000, busy_minutes=(7, 9, 12, 8, 11, 6, 10, 13, 9, 7, 4, 8, 6, 5, 3, 2),
    )  # fmt: skip
    background.activity.agents_running = background.activity.background_agents = 2
    background.activity.subagents = [
        SubAgent(kind="Explore", description="Check every page that still uses the old "
                 "discount rules", model="haiku-5-5", background=True,
                 started_at=t0 - 4 * 60 - 10, context_tokens=38_000, tool_calls=23),
        SubAgent(kind="general-purpose", description="Move the cart tests to the pricing "
                 "service", model="sonnet-5-5", background=True, started_at=t0 - 2 * 60 - 5,
                 context_tokens=61_000, tool_calls=14),
    ]  # fmt: skip

    parked = Session(
        agent=AGENT_ID, agent_name=AGENT_NAME,
        session_id="7d1b5e90-demo-0005", pid=39874, cwd=f"{src}/search",
        status=Status.IDLE, raw_status="idle", alive=True,
        started_at=t0 - 26 * 3600, status_since=t0 - 2 * 3600 - 300,
        title="Tune the search ranking weights",
    )  # fmt: skip
    parked.activity = _activity(
        t0, model="claude-sonnet-5-5", branch="ranking", context=44_000, peak=58_000,
        tools={"Read": 23, "Edit": 9, "Bash": 14}, errors=1,
        files=["config/ranking.toml"], turns=[64_000, 91_000],
        prompt="Try boosting exact title matches and rerun the relevance benchmark",
        prompt_ago=2 * 3600 + 420,
        action="said: Exact-title boost of 1.4 wins: NDCG up from 0.71 to 0.78.", out=41_000,
        cache_read=3_100_000, cache_write=220_000, busy_minutes=(),
    )  # fmt: skip

    new = Session(
        agent=AGENT_ID, agent_name=AGENT_NAME,
        session_id="", pid=41611, cwd=f"{src}/infra",
        status=Status.NEW, raw_status="", alive=True, started_at=t0 - 40, status_since=t0 - 40,
        name="infra",
    )  # fmt: skip

    everyone = [plan, permission, docs, background, parked, new]
    for s in everyone:  # transcripts record absolute paths
        if s.activity:
            s.activity.files = {f"{s.cwd}/{f}": at for f, at in s.activity.files.items()}
    return everyone


def peer_sessions(now: float, home: str, started: float | None = None) -> list[Session]:
    """Two sessions from a second demo agent, showing multi-agent badges and limits."""
    t0 = started or now
    src = f"{home}/src"

    background = Session(
        agent=PEER_ID, agent_name=PEER_NAME,
        session_id="9b31d4c0-demo-0004", pid=41388, cwd=f"{src}/storefront",
        status=Status.BUSY, raw_status="CASCADE_RUN_STATUS_RUNNING", alive=True,
        started_at=t0 - 47 * 60, status_since=t0 - 2 * 60 - 12,
        title="Move checkout to the new pricing service",
    )  # fmt: skip
    background.activity = _activity(
        t0, model="gemini-4-neon", branch="pricing-v2", context=412_000, peak=430_000,
        tools={"read_file": 88, "edit_file": 41, "run_command": 33, "invoke_subagent": 4},
        errors=0,
        files=["src/pricing/client.ts", "src/checkout/cart.ts", "src/checkout/summary.tsx",
               "src/checkout/cart.test.ts"],
        turns=[210_000, 184_000], prompt="Switch checkout over to the pricing service and keep "
        "the old discount rules behind a flag", prompt_ago=6 * 60 + 12,
        action="invoke_subagent: Check every page that still uses the old discount rules",
        out=156_000, cache_read=9_700_000,
        cache_write=0, busy_minutes=(7, 9, 12, 8, 11, 6, 10, 13, 9, 7, 4, 8, 6, 5, 3, 2),
    )  # fmt: skip
    background.activity.agents_running = background.activity.background_agents = 2
    background.activity.permission_mode = ""

    new = Session(
        agent=PEER_ID, agent_name=PEER_NAME,
        session_id="", pid=41611, cwd=f"{src}/infra",
        status=Status.NEW, raw_status="", alive=True, started_at=t0 - 40, status_since=t0 - 40,
        name="infra",
    )  # fmt: skip

    everyone = [background, new]
    for s in everyone:
        if s.activity:
            s.activity.files = {f"{s.cwd}/{f}": at for f, at in s.activity.files.items()}
    return everyone


def codex_sessions(now: float, home: str, started: float | None = None) -> list[Session]:
    """The rate-limiting work, done in a third demo agent: Codex asking to leave its sandbox."""
    t0 = started or now
    src = f"{home}/src"
    rollout = Session(
        agent=CODEX_ID, agent_name=CODEX_NAME,
        session_id="019a3c5e-demo-0007", pid=41207, cwd=f"{src}/payments-api",
        status=Status.WAITING, raw_status="asks to run outside the sandbox", alive=True,
        started_at=t0 - 2 * 3600 - 840, status_since=t0 - 75,
        title="Add rate limiting to the public API", waiting_for=WaitReason.PERMISSION,
    )  # fmt: skip
    rollout.activity = _activity(
        t0, model="gpt-6.2-sol", branch="feat/rate-limits", context=148_000, peak=152_000,
        window=400_000, tools={"shell": 58, "apply_patch": 24, "update_plan": 6}, errors=2,
        files=["src/middleware/ratelimit.py", "tests/test_ratelimit.py", "src/settings.py"],
        turns=[48_000, 95_000, 131_000], prompt="Add per-key rate limiting to the public API, "
        "with tests, and roll it out to staging", prompt_ago=11 * 60 + 75,
        action="apply_patch: src/settings.py", out=212_000, cache_read=18_400_000,
        cache_write=0, busy_minutes=(0, 0, 3, 6, 4, 8, 5, 2, 7, 9, 4, 3, 1),
    )  # fmt: skip
    a = rollout.activity
    a.permission_mode = ""  # Codex's default: it asks before leaving its sandbox
    a.waiting_on = "shell: ./scripts/rollout.sh staging"
    a.files = {f"{rollout.cwd}/{f}": at for f, at in a.files.items()}  # recorded absolute
    return [rollout]


def plan_limits(started: float) -> UsageLimits:
    return UsageLimits(
        agent=AGENT_ID,
        agent_name=AGENT_NAME,
        plan="Team",
        captured_at=started - 20,
        windows=(
            LimitWindow("5h", 34.0, started + 2 * 3600 + 41 * 60),
            LimitWindow("week", 61.0, started + 3 * 86400 + 4 * 3600),
        ),
    )


def peer_limits(started: float) -> UsageLimits:
    return UsageLimits(
        agent=PEER_ID,
        agent_name=PEER_NAME,
        plan="AI Pro",
        captured_at=started - 45,
        windows=(
            LimitWindow("5h", 18.0, started + 4 * 3600 + 12 * 60),
            LimitWindow("week", 42.0, started + 5 * 86400 + 2 * 3600),
        ),
    )


def codex_limits(started: float) -> UsageLimits:
    return UsageLimits(
        agent=CODEX_ID,
        agent_name=CODEX_NAME,
        plan="Plus",
        captured_at=started - 75,
        windows=(
            LimitWindow("5h", 12.0, started + 3 * 3600 + 26 * 60),
            LimitWindow("week", 23.0, started + 6 * 86400 + 7 * 3600),
        ),
    )


class DemoAgent(Agent):
    """Serves the made-up sessions. Timers run from when it was created."""

    id = AGENT_ID
    name = AGENT_NAME

    def __init__(
        self,
        options: AgentOptions | None = None,
        *,
        home: str,
        started: float,
        only_primary: bool = False,
    ) -> None:
        super().__init__(options)
        self.home = home
        self.started = started
        self.only_primary = only_primary
        self.tick = 0  # advances each refresh so the busy session's action changes

    def available(self) -> bool:
        return True

    def sessions(self, now: float) -> list[Session]:
        self.tick += 1
        all_sessions = sessions(now, self.home, started=self.started, tick=self.tick * 8)
        if self.only_primary:  # the others are the other demo agents'
            return [s for s in all_sessions if s.pid not in (41207, 41388, 41611)]
        return all_sessions

    def usage_limits(self, now: float) -> UsageLimits:
        return plan_limits(self.started)


class DemoPeerAgent(Agent):
    """A second demo adapter so `--demo` shows multi-agent badges and limits."""

    id = PEER_ID
    name = PEER_NAME

    def __init__(self, options: AgentOptions | None = None, *, home: str, started: float) -> None:
        super().__init__(options)
        self.home = home
        self.started = started

    def available(self) -> bool:
        return True

    def sessions(self, now: float) -> list[Session]:
        return peer_sessions(now, self.home, started=self.started)

    def usage_limits(self, now: float) -> UsageLimits:
        return peer_limits(self.started)


class DemoCodexAgent(Agent):
    """A third demo adapter, so `--demo` shows every kind of agent caseback reads."""

    id = CODEX_ID
    name = CODEX_NAME

    def __init__(self, options: AgentOptions | None = None, *, home: str, started: float) -> None:
        super().__init__(options)
        self.home = home
        self.started = started

    def available(self) -> bool:
        return True

    def sessions(self, now: float) -> list[Session]:
        return codex_sessions(now, self.home, started=self.started)

    def usage_limits(self, now: float) -> UsageLimits:
        return codex_limits(self.started)


def demo_agents(*, home: str, started: float) -> list[Agent]:
    """The demo adapters together, for `caseback --demo`: Claude Code, Codex CLI and
    Antigravity CLI, each with made-up sessions and limits."""
    return [
        DemoAgent(home=home, started=started, only_primary=True),
        DemoCodexAgent(home=home, started=started),
        DemoPeerAgent(home=home, started=started),
    ]


def usage_report(now: float, days: int) -> usage.Report:
    """A fixed example for U. No personal history is opened during a demo."""
    daily = [22000, 28000, 87000, 42000, 0, 12000, 25000, 0, 53000, 11000] * 3
    daily = daily[-days:]
    total = sum(daily)
    n = 1 if days == 7 else 3
    return usage.Report(
        days,
        daily,
        models=[
            ("claude", "sonnet", 6 * n, total // 2),
            ("codex", "gpt-6.2-sol", 4 * n, total // 3),
            ("antigravity", "gemini-3.1-pro", 3 * n, total - total // 2 - total // 3),
        ],
        resets=[("claude", "5h", n, 26.0), ("codex", "week", n, 18.0)],
        accepted=8 * n,
        overrides=2 * n,
        costs={
            (AGENT_ID, "sonnet", "", "code", learning.digest("Team"), "5h"): [3.0, 2.0, 4.0, 3.0]
            * n,
            (CODEX_ID, "gpt-6.2-sol", "", "review", learning.digest("Plus"), "5h"): [
                2.0,
                2.0,
                1.0,
                3.0,
            ]
            * n,
        },
        demo_names={AGENT_ID: "claude", CODEX_ID: "codex"},
    )
