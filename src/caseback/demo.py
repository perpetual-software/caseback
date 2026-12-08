"""Made-up sessions for `caseback --demo`, the README screenshot and the snapshot tests.

The demo is an ordinary agent adapter, so it goes through the same path as a
real agent. Nothing here touches the disk, so the demo is safe to record and share.
"""

from __future__ import annotations

from collections import Counter

from caseback.agents.base import Agent, AgentOptions
from caseback.model import Activity, Event, LimitWindow, Session, Status, Tokens, UsageLimits

AGENT_ID = "demo"
AGENT_NAME = "Claude Code (demo)"

_BUSY_STEPS = (
    "Read: src/checkout/cart.ts",
    "Edit: src/checkout/cart.ts",
    "Bash: npm test -- checkout",
    "Grep: applyDiscount",
    "Edit: src/pricing/client.ts",
)


def _activity(
    now: float,
    *,
    model: str,
    branch: str,
    context: int,
    peak: int,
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
    """Five sessions that show off every state. `started` anchors the timers in live mode."""
    t0 = started or now
    src = f"{home}/src"

    waiting = Session(
        agent=AGENT_ID, agent_name=AGENT_NAME,
        session_id="5f0c2a7e-demo-0001", pid=41207, cwd=f"{src}/payments-api",
        status=Status.WAITING, raw_status="idle", alive=True,
        started_at=t0 - 2 * 3600 - 840, status_since=t0 - 75,
        title="Add rate limiting to the public API",
    )  # fmt: skip
    waiting.activity = _activity(
        t0, model="claude-opus-5-5", branch="feat/rate-limits", context=148_000, peak=152_000,
        tools={"Read": 61, "Edit": 24, "Bash": 19, "Grep": 12, "Write": 3}, errors=2,
        files=["src/middleware/ratelimit.py", "tests/test_ratelimit.py", "src/settings.py"],
        turns=[48_000, 95_000, 131_000], prompt="Add per-key rate limiting to the public API, "
        "with tests, and roll it out to staging", prompt_ago=11 * 60 + 75,
        action="Bash: ./deploy.sh staging", out=212_000, cache_read=18_400_000,
        cache_write=640_000, busy_minutes=(0, 0, 3, 6, 4, 8, 5, 2, 7, 9, 4, 3, 1),
    )  # fmt: skip
    waiting.activity.waiting_on = "Bash: ./deploy.sh staging"

    busy = Session(
        agent=AGENT_ID, agent_name=AGENT_NAME,
        session_id="9b31d4c0-demo-0002", pid=41388, cwd=f"{src}/storefront",
        status=Status.BUSY, raw_status="busy", alive=True,
        started_at=t0 - 47 * 60, status_since=t0 - 6 * 60 - 12,
        title="Move checkout to the new pricing service",
    )  # fmt: skip
    busy.activity = _activity(
        t0, model="claude-opus-5-5", branch="pricing-v2", context=412_000, peak=430_000,
        tools={"Read": 88, "Edit": 41, "Bash": 33, "Agent": 4, "Grep": 27, "Glob": 9}, errors=0,
        files=["src/pricing/client.ts", "src/checkout/cart.ts", "src/checkout/summary.tsx",
               "src/checkout/cart.test.ts"],
        turns=[210_000, 184_000], prompt="Switch checkout over to the pricing service and keep "
        "the old discount rules behind a flag", prompt_ago=6 * 60 + 12,
        action=_BUSY_STEPS[(tick // 25) % len(_BUSY_STEPS)], out=156_000, cache_read=9_700_000,
        cache_write=880_000, busy_minutes=(7, 9, 12, 8, 11, 6, 10, 13, 9, 7, 4, 8, 6, 5, 3, 2),
    )  # fmt: skip
    busy.activity.agents_running = 2

    tests = Session(
        agent=AGENT_ID, agent_name=AGENT_NAME,
        session_id="c27e88b1-demo-0003", pid=41502, cwd=f"{src}/ledger",
        status=Status.BUSY, raw_status="busy", alive=True,
        started_at=t0 - 19 * 60, status_since=t0 - 2 * 60 - 40,
        title="Find the flaky integration test",
    )  # fmt: skip
    tests.activity = _activity(
        t0, model="claude-sonnet-5-5", branch="main", context=61_000, peak=61_000,
        tools={"Bash": 22, "Read": 17, "Grep": 6}, errors=5, files=[],
        turns=[52_000], prompt="tests/integration/test_settlement.py fails about one run in ten. "
        "Find out why", prompt_ago=2 * 60 + 40,
        action="Bash: pytest tests/integration/test_settlement.py -x --count 20",
        out=38_000, cache_read=2_100_000, cache_write=150_000,
        busy_minutes=(4, 6, 3, 5, 2, 1),
    )  # fmt: skip

    idle = Session(
        agent=AGENT_ID, agent_name=AGENT_NAME,
        session_id="e4a6f019-demo-0004", pid=40991, cwd=f"{src}/docs",
        status=Status.IDLE, raw_status="idle", alive=True,
        started_at=t0 - 5 * 3600, status_since=t0 - 23 * 60,
        title="Write the v2 upgrade guide",
    )  # fmt: skip
    idle.activity = _activity(
        t0, model="claude-opus-5-5", branch="docs/v2-upgrade", context=96_000, peak=120_000,
        tools={"Read": 40, "Write": 6, "Edit": 15, "WebFetch": 4}, errors=0,
        files=["guides/upgrade-v2.md", "guides/index.md"], turns=[80_000, 66_000, 142_000, 58_000],
        prompt="Turn the v2 changelog into an upgrade guide with a before/after example for "
        "each breaking change", prompt_ago=31 * 60,
        action="said: The guide is ready for review in guides/upgrade-v2.md.", out=74_000,
        cache_read=5_300_000, cache_write=410_000, busy_minutes=(),
    )  # fmt: skip
    idle.activity.recap = (
        "Drafted the v2 upgrade guide with an example for each of the 7 breaking changes. "
        "Next: check the config migration table with the API team."
    )
    idle.activity.recap_at = t0 - 23 * 60
    idle.activity.last_turn_end = t0 - 23 * 60

    new = Session(
        agent=AGENT_ID, agent_name=AGENT_NAME,
        session_id="", pid=41611, cwd=f"{src}/infra",
        status=Status.NEW, raw_status="", alive=True, started_at=t0 - 40, status_since=t0 - 40,
        name="infra",
    )  # fmt: skip

    everyone = [waiting, busy, tests, idle, new]
    for s in everyone:  # transcripts record absolute paths
        if s.activity:
            s.activity.files = {f"{s.cwd}/{f}": at for f, at in s.activity.files.items()}
    return everyone


def plan_limits(started: float) -> UsageLimits:
    return UsageLimits(
        agent=AGENT_ID,
        agent_name=AGENT_NAME,
        captured_at=started - 20,
        windows=(
            LimitWindow("5h", 34.0, started + 2 * 3600 + 41 * 60),
            LimitWindow("week", 61.0, started + 3 * 86400 + 4 * 3600),
        ),
    )


class DemoAgent(Agent):
    """Serves the made-up sessions. Timers run from when it was created."""

    id = AGENT_ID
    name = AGENT_NAME

    def __init__(self, options: AgentOptions | None = None, *, home: str, started: float) -> None:
        super().__init__(options)
        self.home = home
        self.started = started
        self.tick = 0  # advances each refresh so the busy session's action changes

    def available(self) -> bool:
        return True

    def sessions(self, now: float) -> list[Session]:
        self.tick += 1
        return sessions(now, self.home, started=self.started, tick=self.tick * 8)

    def usage_limits(self, now: float) -> UsageLimits:
        return plan_limits(self.started)
