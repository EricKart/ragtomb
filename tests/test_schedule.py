"""schedule.py: tiers, jitter, pacing."""

from __future__ import annotations

import itertools
import random
import time

import anyio
import pytest

from ragtomb.schedule import Pacer, base_interval, offsets


@pytest.mark.parametrize("t, gap", [(0, 0.25), (4.99, 0.25), (5, 1.0), (59.9, 1.0), (60, 5.0), (599, 5.0)])
def test_base_interval_tiers(t, gap):
    assert base_interval(t) == gap


def test_offsets_start_at_t0_and_stay_below_max_wait():
    o = list(offsets(600, rng=random.Random(1)))
    assert o[0] == 0.0 and o[-1] < 600 and o == sorted(o)


def test_offsets_jitter_is_within_10_percent_per_gap():
    o = list(offsets(120, rng=random.Random(2)))
    for a, b in itertools.pairwise(o):
        gap, base = b - a, base_interval(a)
        assert base * 0.9 - 1e-9 <= gap <= base * 1.1 + 1e-9


def test_offsets_counts_match_the_design():
    o = list(offsets(600, rng=random.Random(3), jitter=0))
    assert sum(t < 5 for t in o) == 20  # 250 ms for 5 s
    assert sum(5 <= t < 60 for t in o) == 55  # 1 s for 55 s
    assert sum(t >= 60 for t in o) == 108  # 5 s for 540 s


def test_jitter_breaks_periodicity():
    o = list(offsets(5, rng=random.Random(4)))
    gaps = {round(b - a, 6) for a, b in itertools.pairwise(o)}
    assert len(gaps) > 5  # not a fixed grid


def test_pacer_caps_in_flight_and_rate():
    pacer = Pacer(max_in_flight=2, max_rate=50)
    active, peak, starts = 0, 0, []

    async def job():
        nonlocal active, peak
        async with pacer.slot():
            starts.append(time.monotonic())
            active += 1
            peak = max(peak, active)
            await anyio.sleep(0.05)
            active -= 1

    async def main():
        async with anyio.create_task_group() as tg:
            for _ in range(10):
                tg.start_soon(job)

    anyio.run(main)
    assert peak <= 2
    starts.sort()
    assert all(b - a >= 1 / 50 - 0.005 for a, b in itertools.pairwise(starts))
