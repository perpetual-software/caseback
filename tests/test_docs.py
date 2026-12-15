"""Checks on the documentation: the guide's example adapter works, and the README
renders on PyPI as well as on GitHub."""

from __future__ import annotations

import os
import re
from pathlib import Path

from caseback.agents.base import Agent
from caseback.agents.contract import check_agent
from caseback.model import Status

from conftest import NOW

ROOT = Path(__file__).resolve().parent.parent
GUIDE = ROOT / "docs" / "adding-an-agent.md"
README = ROOT / "README.md"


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


def test_readme_links_work_on_pypi() -> None:
    # PyPI shows the README as the project page but can't resolve paths in the repository,
    # so every link and image must be a full URL or a link to a heading.
    text = README.read_text()
    inline = re.findall(r"\]\(([^)\s]+)\)", text)
    defined = dict(re.findall(r"^\[([^\]]+)\]: (\S+)$", text, re.M))
    targets = inline + list(defined.values())
    assert targets
    assert [t for t in targets if not t.startswith(("https://", "#"))] == []
    used = set(re.findall(r"\]\[([^\]]+)\]", text))
    assert used <= defined.keys()


def test_the_readmes_config_examples_are_read_without_complaint(tmp_path: Path) -> None:
    from caseback.config import load_config

    routing, projects, sending, teams_cfg = re.findall(
        r"```toml\n(.*?)```", README.read_text(), re.S
    )
    path = tmp_path / "config.toml"
    path.write_text(routing + "\n" + projects)
    config = load_config(path)
    assert config.warnings == ()
    assert not config.learn
    project = config.project(str(Path.home() / "Code/work/repo"))
    assert project.allow == ("claude", "codex")
    assert project.prefer == "claude"
    assert project.strategy == "quality"
    assert config.roles["review"].read_only
    assert [c.agent for c in config.roles["review"].candidates] == ["codex", "claude"]
    assert not config.send_enabled
    path.write_text(sending)
    config = load_config(path)
    assert config.warnings == ()
    assert config.send_enabled
    path.write_text(teams_cfg)
    config = load_config(path)
    assert config.warnings == ()
    assert config.teams.enabled
    assert config.teams.max_agents == 4
    assert config.teams.max_depth == 1
