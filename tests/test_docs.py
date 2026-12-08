"""The example adapter in docs/adding-an-agent.md must keep working."""

from __future__ import annotations

import os
import re
from pathlib import Path

from caseback.agents.base import Agent
from caseback.agents.contract import check_agent
from caseback.model import Status

from conftest import NOW

GUIDE = Path(__file__).resolve().parent.parent / "docs" / "adding-an-agent.md"


def example_agent() -> type[Agent]:
    blocks = re.findall(r"```python\n(.*?)```", GUIDE.read_text(), re.S)
    namespace: dict[str, object] = {}
    exec(blocks[0], namespace)
    cls = namespace["ExampleAgent"]
    assert isinstance(cls, type)
    assert issubclass(cls, Agent)
    return cls


def test_the_documented_example_adapter_works(tmp_path: Path) -> None:
    (tmp_path / "s1.pid").write_text(str(os.getpid()))
    (tmp_path / "s2.pid").write_text("not a pid")
    agent = example_agent()(root=tmp_path)  # type: ignore[call-arg]

    assert agent.available()
    [session] = agent.sessions(NOW)
    assert (session.agent, session.status) == ("example", Status.BUSY)
    assert check_agent(agent, NOW) == []
