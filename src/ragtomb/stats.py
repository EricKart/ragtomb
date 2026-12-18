"""Statistics across trials: Kaplan-Meier survival curve, p50/p95 time-to-clean, and counts.

Written by the AI on 18 Dec 2026 at the author's request. Explained in learning/11-statistics.md.

The problem: a trial that still leaks when we stop watching has no TTC. We only know it is longer than
we watched ("right-censored"). Dropping it deletes the worst results; calling it max_wait invents a number.
Kaplan-Meier keeps it: S(t) is the share of trials still leaking after t, and a censored trial counts as
"still being watched" until its censoring time, then leaves without pulling the curve down.

Decisions:
* cleared -> an event at ttc_s. never_cleared -> censored at observed_s. At equal times events come
  first (the convention: a trial censored at t was still being watched at t).
* error and inconclusive are not in the curve (they measured nothing) but are always counted and shown.
* A class that ran out of questions while leaking (`cut_short`) is censored at its last probe, not dropped:
  slow trials are the ones that run out, so dropping them would flatter the target.
* A trial whose positive control failed is inconclusive for every class, even if it has outcomes.
* Percentile p = the first time S(t) <= 1 - p. If the curve never gets there it is "not reached", and all
  we can say is "longer than `watched_s`".
* TTC is an interval [last LEAK, first stable CLEAN], so each percentile has a lower bound too: the same
  percentile over the lower ends. A gap between them means coarse probing, or an ERROR late in a trial.
* With fewer than 20 measured trials p95 is simply the slowest one. `p95_is_slowest` says so.
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from .events import read_events
from .trial import ClassOutcome, TrialResult

_EPS = 1e-9  # S is a product of fractions: 0.05 can come out as 0.05000000000000004


@dataclass(frozen=True)
class Duration:
    """How long one trial leaked: exactly `t`, or at least `t` if censored."""

    t: float
    censored: bool = False


def survival_curve(durations: Iterable[Duration]) -> list[tuple[float, float]]:
    """Kaplan-Meier steps [(t, S(t))], starting at (0, 1). S(t) is the share still leaking after t."""
    d = list(durations)
    at_risk, s = len(d), 1.0
    curve = [(0.0, 1.0)]
    for t in sorted({x.t for x in d}):
        cleared = sum(x.t == t and not x.censored for x in d)
        if cleared:
            s *= 1 - cleared / at_risk
            curve.append((t, s))
        at_risk -= sum(x.t == t for x in d)
    return curve


def percentile(curve: Sequence[tuple[float, float]], p: float) -> float | None:
    """First time by which a share p of trials had cleared, or None if the curve never gets there."""
    return next((t for t, s in curve if s <= 1 - p + _EPS), None)


@dataclass
class ClassStats:
    """One scenario and probe class, over all trials that tried it."""

    scenario: str
    probe_class: str
    trials: int = 0
    leaked: int = 0  # measured trials with at least one LEAK after t0
    cleared: int = 0
    never_cleared: int = 0
    cut_short: int = 0  # ran out of questions while still leaking: censored
    errors: int = 0
    inconclusive: int = 0
    flaps: int = 0
    source_only: int = 0
    layers: Counter[str] = field(default_factory=Counter)  # inferred layer -> leaking trials
    confirmed: int = 0  # leaking trials whose layer a look inside the stores confirmed
    contradicted: int = 0
    curve: list[tuple[float, float]] = field(default_factory=list)
    watched_s: float = 0.0  # the longest any measured trial was followed (to clean, or to giving up)
    p50: float | None = None  # None: not reached
    p50_lo: float | None = None
    p95: float | None = None
    p95_lo: float | None = None

    @property
    def measured(self) -> int:
        return self.cleared + self.never_cleared + self.cut_short

    @property
    def p95_is_slowest(self) -> bool:
        return 0 < self.measured < 20


def class_stats(scenario: str, probe_class: str, results: Iterable[TrialResult]) -> ClassStats:
    """Summarise one probe class. `results` may hold other scenarios; they are ignored."""
    st = ClassStats(scenario, probe_class)
    point: list[Duration] = []
    low: list[Duration] = []
    for r in results:
        if r.scenario != scenario or (probe_class not in r.pools and probe_class not in r.outcomes):
            continue  # the class was not part of this trial (P5 without sessions)
        st.trials += 1
        o: ClassOutcome | None = r.outcomes.get(probe_class)
        if r.status == "inconclusive" or (o is not None and o.status == "inconclusive" and not o.leaks):
            st.inconclusive += 1
            continue
        if o is None or o.status == "error":
            st.errors += 1
            continue
        if o.status == "cleared":
            assert o.ttc_s is not None
            st.cleared += 1
            point.append(Duration(o.ttc_s))
            low.append(Duration(o.ttc_s if o.ttc_lo_s is None else o.ttc_lo_s))
        else:
            st.never_cleared += o.status == "never_cleared"
            st.cut_short += o.status == "inconclusive"
            point.append(Duration(o.observed_s, censored=True))
            low.append(Duration(o.observed_s, censored=True))
        st.flaps += o.flaps
        st.source_only += o.source_only
        if o.leaks:
            st.leaked += 1
            st.layers[o.layer or "unknown"] += 1
            st.confirmed += o.inside == "confirmed"
            st.contradicted += o.inside == "contradicted"

    if not point:
        return st
    st.curve = survival_curve(point)
    st.watched_s = max(x.t for x in point)
    low_curve = survival_curve(low)
    st.p50, st.p95 = percentile(st.curve, 0.5), percentile(st.curve, 0.95)
    st.p50_lo, st.p95_lo = _low(low_curve, 0.5, st.p50), _low(low_curve, 0.95, st.p95)
    return st


def _low(curve: Sequence[tuple[float, float]], p: float, point: float | None) -> float | None:
    """Lower bound of a percentile. Never above the point estimate: moving an event before a censoring
    can leave the lower curve higher at the end, and so reach p later or not at all."""
    if point is None:
        return None
    lo = percentile(curve, p)
    return point if lo is None else min(point, lo)


def summarise(results: Sequence[TrialResult]) -> list[ClassStats]:
    """Every scenario and class in the order they first appear."""
    pairs = dict.fromkeys((r.scenario, pc) for r in results for pc in (*r.pools, *r.outcomes))
    scenarios = list(dict.fromkeys(s for s, _ in pairs))
    return [class_stats(s, pc, results) for s in scenarios for pc in sorted({c for x, c in pairs if x == s})]


def load_results(path: str | Path) -> list[TrialResult]:
    """Trial results from a run's events.jsonl, so every number can be rebuilt without probing again."""
    out = []
    for ev in read_events(path, kind="trial_result"):
        d = dict(ev["result"])
        d["outcomes"] = {pc: ClassOutcome(**o) for pc, o in d["outcomes"].items()}
        out.append(TrialResult(**d))
    return out


def fmt_percentile(st: ClassStats, p: float) -> str:
    """'12.3 s', '28.4 s (≥ 9.0)' when the interval is wide, '> 60 s' when not reached, '-' with no data."""
    if not st.measured:
        return "-"
    v, lo = (st.p50, st.p50_lo) if p == 0.5 else (st.p95, st.p95_lo)
    if v is None:
        return f"> {math.floor(st.watched_s)} s"
    wide = lo is not None and v - lo > max(2.0, 0.1 * v)
    return f"{v:.1f} s" + (f" (≥ {lo:.1f})" if wide else "")
