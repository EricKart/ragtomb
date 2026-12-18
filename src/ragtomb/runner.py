"""Runs the trials of a run: one after another, or all at once (only the demo does that).

One at a time is the default because a trial measures time, and other trials add load and share the target's
caches. The demo runs them together to fit into a minute. That is safe there: each canary has its own questions,
far from the others', and the demo app is known to keep up.
"""

from __future__ import annotations

import random
from collections.abc import Callable, Sequence

import anyio
import httpx

from .adapters import Store
from .canary import Canary, CanaryFactory, Embed
from .config import Config
from .events import EventLog
from .paraphrase import ProbeSets, build_probe_sets
from .probes import ProbeClient
from .schedule import Pacer
from .trial import Trial, TrialConfig, TrialResult

Prepared = tuple[str, int, Canary, ProbeSets]  # scenario, trial number, canary, its questions


def prepare(scenarios: Sequence[str], n: int, embed: Embed | None) -> list[Prepared]:
    """All canaries and questions up front. Takes about half a second each with an embedder."""
    factory = CanaryFactory(embed)
    out = []
    for scenario in scenarios:
        for i in range(n):
            c = factory.new()
            out.append((scenario, i, c, build_probe_sets(c, embed)))
    return out


async def run_one_by_one(
    cfg: Config, http: httpx.AsyncClient, log: EventLog, tc: TrialConfig, scenarios: Sequence[str], n: int,
    embed: Embed | None, on_result: Callable[[TrialResult], None], stores: Sequence[Store] = (),
) -> None:
    factory, probes = CanaryFactory(embed), ProbeClient(cfg, http)
    for scenario in scenarios:
        for i in range(n):
            c = factory.new()
            sets = build_probe_sets(c, embed)
            on_result(await Trial(cfg, http, probes, log, c, i, scenario, tc, Pacer(), sets=sets,
                                  stores=stores).run())


async def run_together(
    cfg: Config, http: httpx.AsyncClient, log: EventLog, tc: TrialConfig, trials: Sequence[Prepared], pacer: Pacer,
    on_result: Callable[[TrialResult], None], stores: Sequence[Store] = (),
) -> None:
    """Every trial at once, sharing one pacer, so the total load stays capped."""
    probes = ProbeClient(cfg, http)

    async def one(scenario: str, i: int, c: Canary, sets: ProbeSets) -> None:
        on_result(await Trial(cfg, http, probes, log, c, i, scenario, tc, pacer, random.Random(), sets,
                              stores).run())

    async with anyio.create_task_group() as tg:
        for t in trials:
            tg.start_soon(one, *t)
