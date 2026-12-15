"""Summaries shared by U in the dashboard and caseback usage."""

from __future__ import annotations

import sqlite3
from collections import Counter
from dataclasses import dataclass, field

from caseback import learning
from caseback.model import Snapshot
from caseback.ui.text import clean, tokens

DISABLED = "Usage history is off. Set learn = true under [routing] in config.toml and restart."


@dataclass
class Report:
    days: int
    daily: list[int] = field(default_factory=list)
    models: list[tuple[str, str, int, int]] = field(default_factory=list)
    resets: list[tuple[str, str, int, float]] = field(default_factory=list)
    accepted: int = 0
    overrides: int = 0
    costs: dict[learning.CostKey, list[float]] = field(default_factory=dict)
    team_count: int = 0
    team_providers: list[tuple[str, int, int]] = field(default_factory=list)
    error: str = ""
    demo_names: dict[str, str] = field(default_factory=dict)

    def lines(self, snap: Snapshot | None = None) -> list[str]:
        source = "example data" if self.demo_names else "observed locally"
        result = [f"Usage   ·   last {self.days} days   ·   {source}"]
        if self.error:
            return [*result, self.error]
        if (
            not self.models
            and not self.costs
            and not self.resets
            and not self.team_providers
            and not (self.accepted + self.overrides)
        ):
            return [
                *result,
                "",
                "Waiting for activity. Keep the dashboard open while you work.",
                "Estimates need at least 3 isolated turns with fresh usage reports.",
            ]
        total = self.accepted + self.overrides
        if total:
            result.append(
                f"Auto   {self.accepted}/{total} recommendations taken "
                f"({self.accepted / total:.0%})   ·   {self.overrides} overrides"
            )
        if self.models:
            result += [
                "",
                "Output tokens   ·   oldest to newest",
                f"  Daily    {_graph(self.daily)}   {tokens(sum(self.daily))} total",
            ]
            weekly = [sum(self.daily[max(0, i - 7) : i]) for i in range(len(self.daily), 0, -7)]
            result.append(f"  Weekly   {_graph(weekly[::-1])}   {tokens(weekly[0])} last 7 days")
            result.append("")
            for agent, model, count, output in self.models:
                unit = "session" if count == 1 else "sessions"
                result.append(
                    f"  {agent}  {model or 'unknown'}   ·   {count} {unit}"
                    f"   ·   {tokens(output)} out"
                )
        if self.costs:
            result += ["", "Typical turn   ·   median share of each allowance"]
            limits = {lim.agent: lim for lim in snap.limits} if snap else {}
            for key, values in sorted(self.costs.items()):
                agent, model, effort, role, plan, window = key
                label = self.demo_names.get(agent, agent)
                name = " ".join(filter(None, (label, model or "default model", effort, role)))
                result.append(f"  {name}   ·   {window}")
                unit = "sample" if len(values) == 1 else "samples"
                info = f"  ↳ {len(values)} {unit}"
                if (cost := learning.typical_cost(values)) is not None:
                    info += f"   ·   {cost:.2g}%/turn"
                    if snap and (lim := limits.get(agent)) and learning.digest(lim.plan) == plan:
                        est = learning.History(costs={key: values}).estimate(
                            lim, model, effort, role, snap.taken_at
                        )
                        if est:
                            info += f"   ·   ~{est.remaining} left ({est.confidence} confidence)"
                elif len(values) < learning.MIN_SAMPLES:
                    info += "   learning"
                else:
                    info += "   ·   change too small to estimate"
                result.append(info)
        if self.team_providers:
            team_total = sum(output for _, _, output in self.team_providers)
            t_unit = "team" if self.team_count == 1 else "teams"
            result += [
                "",
                f"Teams   ·   {self.team_count} {t_unit}   ·   {tokens(team_total)} out",
            ]
            for agent, count, output in self.team_providers:
                label = self.demo_names.get(agent, agent)
                unit = "session" if count == 1 else "sessions"
                share = f" ({output / team_total:.0%})" if team_total else ""
                result.append(f"  {label}   ·   {count} {unit}   ·   {tokens(output)} out{share}")
        if self.resets:
            result += ["", "Unused at reset   ·   average of last readings before reset"]
            for agent, window, n, unused in self.resets:
                result.append(f"  {agent}  {window}   {unused:.0f}%   ·   {n} observed")
        return ["  " + clean(line) if line.startswith(" ") else clean(line) for line in result]


def _graph(values: list[int]) -> str:
    peak = max(values) or 1
    return "".join("·" if not n else "▁▂▃▄▅▆▇█"[round(7 * n / peak)] for n in values)


def report(now: float, days: int = 30) -> Report:
    result = Report(days, daily=[0] * days)
    since = now - days * learning.DAY
    try:
        if not learning.path().exists():
            return result
        with learning.reader() as db:
            result.models = db.execute(
                """SELECT agent,model,count(distinct session),sum(delta)
                    FROM activity WHERE at>? GROUP BY agent,model ORDER BY sum(delta) DESC""",
                (since,),
            ).fetchall()
            for at, delta in db.execute("SELECT at,delta FROM activity WHERE at>?", (since,)):
                if at <= now:
                    # Near the left edge, floating-point subtraction can round up a day.
                    age = min(days - 1, int((now - at) // learning.DAY))
                    result.daily[days - 1 - age] += delta
            result.resets = db.execute(
                """SELECT agent,window,count(*),avg(unused)
                    FROM resets WHERE at>? GROUP BY agent,window""",
                (since,),
            ).fetchall()
            choices = Counter(
                dict(
                    db.execute(
                        "SELECT kind,count(*) FROM launches WHERE at>? GROUP BY kind", (since,)
                    )
                )
            )
            result.accepted = choices["auto"]
            result.overrides = choices["override"]
            for agent, model, effort, role, plan, window, cost in db.execute(
                "SELECT agent,model,effort,role,plan,window,cost FROM turns WHERE at>?", (since,)
            ):
                result.costs.setdefault((agent, model, effort, role, plan, window), []).append(cost)
            try:
                result.team_count = (
                    db.execute(
                        "SELECT count(distinct team) FROM activity WHERE at>? AND team!=''",
                        (since,),
                    ).fetchone()[0]
                    or 0
                )
                result.team_providers = db.execute(
                    """SELECT agent,count(distinct session),sum(delta)
                        FROM activity WHERE at>? AND team!=''
                        GROUP BY agent ORDER BY sum(delta) DESC""",
                    (since,),
                ).fetchall()
            except sqlite3.OperationalError:
                pass  # older v1 read-only database before first write upgrades it
    except learning.ERRORS:
        result.error = "Can't read usage history"
    return result
