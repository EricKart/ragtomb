"""Watch the stores during a trial, then compare them with the inferred layers.

A store is asked before t0 and about once a second after it. Two rules keep it honest:

* Positive control: a store that didn't show the canary before t0 proves nothing after it. A wrong table name would
  otherwise look like a clean index.
* Between two looks a store may change. "It held the canary at time t" counts only if the look before and the look
  after t agree. Otherwise that leak says nothing.

Verdict per probe class, over the leaks that can be judged:
    confirmed      a store of the named kind held the canary every time. For a cache or chat memory only leaks after
                   the index was clean count, if an index is being watched: before that, retrieval could have answered.
    contradicted   none of those stores held it at any of these leaks
    None           mixed, or nothing to judge by
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import anyio
import anyio.to_thread

from .adapters import Needle, Role, Store
from .attribution import EITHER, EXACT, MEMORY, REPLICA, RETRIEVAL, SEMANTIC

ROLES: dict[str, frozenset[str]] = {
    RETRIEVAL: frozenset({"retrieval"}), REPLICA: frozenset({"retrieval"}), MEMORY: frozenset({"memory"}),
    EXACT: frozenset({"cache", "exact_cache"}), SEMANTIC: frozenset({"cache", "semantic_cache"}),
    EITHER: frozenset({"cache", "exact_cache", "semantic_cache"}),
}


@dataclass(frozen=True)
class Look:
    start: float  # seconds after t0, when the question was sent to the store
    end: float  # when the answer was back
    held: bool


@dataclass
class Trace:
    """What one store showed in one trial."""

    role: Role
    before: bool = False  # it held the canary just before t0
    looks: list[Look] = field(default_factory=list)

    def held_at(self, t: float) -> bool | None:
        earlier = next((x.held for x in reversed(self.looks) if x.end <= t), None)
        later = next((x.held for x in self.looks if x.start >= t), None)
        earlier = self.before if earlier is None else earlier
        return earlier if later is None or earlier == later else None


@dataclass(frozen=True)
class Finding:
    verdict: str | None  # "confirmed", "contradicted" or None
    stores: tuple[str, ...] = ()  # the stores of the named kind that held the canary


def compare(layer: str | None, leaks: Sequence[float], traces: Mapping[str, Trace]) -> Finding:
    """Does what the stores showed agree with the inferred layer? `leaks`: send times, seconds after t0."""
    usable = {n: t for n, t in traces.items() if t.before}
    named = {n: t for n, t in usable.items() if t.role in ROLES.get(layer or "", ())}
    if not named:
        return Finding(None)
    index = [t for t in usable.values() if t.role == "retrieval"]
    if layer not in (RETRIEVAL, REPLICA):
        # Without an index to watch, only the last leak: the one furthest from any index lag.
        leaks = [t for t in leaks if all(x.held_at(t) is False for x in index)] if index else leaks[-1:]
    yes = no = 0
    holders: dict[str, None] = {}
    for t in leaks:
        held = {n: x.held_at(t) for n, x in named.items()}
        if any(held.values()):
            yes += 1
            holders |= dict.fromkeys(n for n, h in held.items() if h)
        elif all(h is False for h in held.values()):
            no += 1
    if yes and not no:
        return Finding("confirmed", tuple(holders))
    return Finding("contradicted" if no and not yes else None, tuple(holders))


class Watch:
    """The looks of one trial. A store that fails is dropped for the rest of it; the trial goes on."""

    def __init__(self, stores: Sequence[Store], needle: Needle, log: Callable[..., Any]) -> None:
        self.needle, self.log = needle, log
        self.stores = [s for s in stores if s.can_judge(needle.scenario)]
        self.traces = {s.name: Trace(s.role) for s in self.stores}

    async def _look(self, s: Store) -> tuple[int, int, bool] | None:
        start = time.monotonic_ns()
        try:
            held = await anyio.to_thread.run_sync(s.contains, self.needle, abandon_on_cancel=True)
        except Exception as e:  # noqa: BLE001  (any driver error: the store is optional, the trial is not)
            # Only the type: driver messages can quote the connection string.
            self.log("whitebox", store=s.name, error=type(e).__name__)
            self.traces[s.name].before = False
            return None
        return start, time.monotonic_ns(), held

    async def before(self) -> None:
        async def one(s: Store) -> None:
            if got := await self._look(s):
                self.traces[s.name].before = got[2]
                self.log("whitebox", store=s.name, phase="before", held=got[2])

        async with anyio.create_task_group() as tg:
            for s in self.stores:
                tg.start_soon(one, s)

    async def run(self, t0_ns: int, stop: anyio.Event, every: float = 1.0) -> None:
        async def follow(s: Store) -> None:
            trace = self.traces[s.name]
            while trace.before and not stop.is_set():
                if (got := await self._look(s)) is None:
                    return
                look = Look((got[0] - t0_ns) / 1e9, (got[1] - t0_ns) / 1e9, got[2])
                trace.looks.append(look)
                self.log("whitebox", mono_ns=got[0], store=s.name, phase="poll", held=look.held,
                         t_rel_s=round(look.start, 4))
                with anyio.move_on_after(every if look.start < 60 else 5 * every):
                    await stop.wait()

        async with anyio.create_task_group() as tg:
            for s in self.stores:
                tg.start_soon(follow, s)
