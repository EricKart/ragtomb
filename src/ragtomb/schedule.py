"""Probe schedule: when to send each probe after t0, and how to keep the probe load polite.

Written by the AI on 6 Dec 2026 at the author's request. Explained in learning/09-timing-engine.md.

Schedule (DESIGN.md, "Probe schedule"), per probe class:
    0-5 s after t0      every 250 ms   (most lags end here, so resolution matters most)
    5-60 s              every 1 s
    60 s - max_wait     every 5 s
Each gap gets +/-10% jitter, drawn per gap, so probes never line up with the target's periodic jobs.
Jitter moves each gap, not the whole grid: a shifted grid would still have a fixed period.

Politeness: at most `max_in_flight` requests at once (default 4) across all classes, and at most
`max_rate` probe starts per second (default 20), so probing doesn't change what it measures.
"""

from __future__ import annotations

import random
import time
from collections.abc import Iterator
from dataclasses import dataclass

import anyio

# (window end in seconds after t0, gap within that window)
DEFAULT_TIERS: tuple[tuple[float, float], ...] = ((5.0, 0.25), (60.0, 1.0), (float("inf"), 5.0))


def base_interval(t: float, tiers: tuple[tuple[float, float], ...] = DEFAULT_TIERS) -> float:
    """The un-jittered gap to use for a probe sent `t` seconds after t0."""
    for end, gap in tiers:
        if t < end:
            return gap
    return tiers[-1][1]


def offsets(
    max_wait: float,
    *,
    rng: random.Random | None = None,
    jitter: float = 0.10,
    tiers: tuple[tuple[float, float], ...] = DEFAULT_TIERS,
) -> Iterator[float]:
    """Send offsets (seconds after t0) for one probe class: 0, then base gap * (1 +/- jitter) ...

    The first probe goes at t0 exactly: the most important question is "is it still leaking right
    after the delete returned?". The last offset is < max_wait.
    """
    rng = rng or random.Random()
    t = 0.0
    while t < max_wait:
        yield t
        t += base_interval(t, tiers) * (1.0 + rng.uniform(-jitter, jitter))


@dataclass
class Pacer:
    """Shared by all probe classes of a trial: caps concurrency and the start rate.

    Use `async with pacer.slot():` around each request. `slot()` waits for a free in-flight slot,
    then for the rate limit, so the probe's send time is when it actually leaves.
    """

    max_in_flight: int = 4
    max_rate: float = 20.0  # probe starts per second, across all classes

    def __post_init__(self) -> None:
        self._limiter = anyio.CapacityLimiter(self.max_in_flight)
        self._lock = anyio.Lock()
        self._next_start = 0.0  # monotonic seconds

    def slot(self) -> _Slot:
        return _Slot(self)


class _Slot:
    def __init__(self, pacer: Pacer) -> None:
        self.p = pacer

    async def __aenter__(self) -> None:
        await self.p._limiter.acquire()
        try:
            async with self.p._lock:
                now = time.monotonic()
                wait = self.p._next_start - now
                self.p._next_start = max(now, self.p._next_start) + 1.0 / self.p.max_rate
            if wait > 0:
                await anyio.sleep(wait)
        except BaseException:
            self.p._limiter.release()
            raise

    async def __aexit__(self, *exc: object) -> None:
        self.p._limiter.release()


async def sleep_until(deadline_ns: int) -> None:
    """Sleep until a monotonic_ns deadline (no-op if it has passed)."""
    delay = (deadline_ns - time.monotonic_ns()) / 1e9
    if delay > 0:
        await anyio.sleep(delay)
