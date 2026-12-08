"""Stand-in adapters, as a third-party plugin package would ship them."""

from __future__ import annotations

from caseback.agents.base import Agent, AgentOptions
from caseback.model import Activity, LimitWindow, Session, Status, UsageLimits


class OtherAgent(Agent):
    """A minimal but complete adapter for a made-up agent."""

    id = "other"
    name = "Other Agent"

    def available(self) -> bool:
        return True

    def sessions(self, now: float) -> list[Session]:
        status = Status.EXITED if self.options.include_exited else Status.BUSY
        return [
            Session(
                agent=self.id, agent_name=self.name, session_id="o-1", pid=7, cwd="/work/other",
                status=status, raw_status="running", alive=status is Status.BUSY,
                started_at=now - 60, status_since=now - 5, title="Port the parser",
                activity=Activity(model="other-large", last_action="Edit: parser.rs"),
            )
        ]  # fmt: skip

    def usage_limits(self, now: float) -> UsageLimits:
        return UsageLimits(self.id, self.name, now, (LimitWindow("day", 12.0, now + 3600),))


class AbsentAgent(OtherAgent):
    id = "absent"
    name = "Absent Agent"

    def available(self) -> bool:
        return False


class CrashingAgent(OtherAgent):
    id = "crashing"
    name = "Crashing Agent"

    def sessions(self, now: float) -> list[Session]:
        raise RuntimeError("format changed")


class BrokenAgent(OtherAgent):
    id = "broken"

    def __init__(self, options: AgentOptions | None = None) -> None:
        raise ImportError("needs a library that isn't installed")


class NotAnAgent:
    id = "imposter"
