"""SLOs: limits such as "delete.p95 < 60s, revoke.never_cleared == 0", checked against a run's statistics.

    <scenario>[.<class>].<metric> <op> <limit>
    scenario  delete, revoke, update
    class     P1, P2, P3 or P5. Left out: the worst class of that scenario
    metric    p50, p95 (a duration: 60s, 2m) or never_cleared, leaked, flaps (a count of trials or flaps)
    op        <, <=, ==

Three answers, not two. A trial that still leaked when we stopped gives a range ("more than 44 s"), not a
number. "p95 < 60s" is then neither kept nor broken: it is UNDECIDED, and the run exits 2. Calling it a pass
would let a short --max-wait turn every leak green.
"""

from __future__ import annotations

import math
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from .config import parse_duration
from .stats import ClassStats

PERCENTILES = ("p50", "p95")
_RULE = re.compile(
    r"(delete|revoke|update)(?:\.(P[1235]))?\.(p50|p95|never_cleared|leaked|flaps)\s*(<=|<|==)\s*(\S+)")

Status = Literal["PASS", "FAIL", "UNDECIDED"]


@dataclass(frozen=True)
class Slo:
    text: str
    scenario: str
    probe_class: str | None  # None: the worst class
    metric: str
    op: str
    limit: float


@dataclass(frozen=True)
class SloResult:
    slo: Slo
    status: Status
    detail: str


def parse_slos(text: str | None) -> list[Slo]:
    """Raises ValueError that names the rule it can't read."""
    out = []
    for part in filter(None, (p.strip() for p in (text or "").split(","))):
        m = _RULE.fullmatch(part)
        if not m:
            raise ValueError(f"bad SLO {part!r}; use e.g. 'delete.p95 < 60s' or 'revoke.P3.never_cleared == 0'")
        scenario, pc, metric, op, raw = m.groups()
        if metric in PERCENTILES:
            if op == "==":
                raise ValueError(f"bad SLO {part!r}: compare a duration with < or <=")
            limit = parse_duration(raw)
        elif raw.isdigit():
            limit = float(raw)
        else:
            raise ValueError(f"bad SLO {part!r}: {metric} needs a whole number")
        out.append(Slo(part, scenario, pc, metric, op, limit))
    return out


def _range(st: ClassStats, metric: str) -> tuple[float, float]:
    """The values this metric may really have, given what was measured."""
    if not st.measured:
        return 0.0, math.inf
    if metric in PERCENTILES:
        v = st.p50 if metric == "p50" else st.p95
        return (v, v) if v is not None else (math.nextafter(st.watched_s, math.inf), math.inf)
    n = float(getattr(st, metric))
    # A class that ran out of questions while leaking may or may not have cleared later.
    return n, n + (st.cut_short if metric == "never_cleared" else 0)


def _decide(op: str, lo: float, hi: float, limit: float) -> Status:
    if op == "==":
        return "PASS" if lo == hi == limit else "UNDECIDED" if lo <= limit <= hi else "FAIL"
    keeps = (lambda v: v < limit) if op == "<" else (lambda v: v <= limit)
    return "PASS" if keeps(hi) else "UNDECIDED" if keeps(lo) else "FAIL"


def _show(metric: str, lo: float, hi: float) -> str:
    if metric in PERCENTILES:
        return f"{lo:.1f} s" if lo == hi else f"> {math.floor(lo)} s" if lo else "not measured"
    n = f"{lo:g}" if lo == hi else f"{lo:g} to {hi:g}"
    unit = ("flap" if metric == "flaps" else "trial") + ("" if hi == 1 else "s")
    return f"{n} {unit}" if hi < math.inf else "not measured"


def check_slo(slo: Slo, stats: Sequence[ClassStats]) -> SloResult:
    rows = [s for s in stats if s.scenario == slo.scenario and slo.probe_class in (None, s.probe_class)]
    if not rows:
        return SloResult(slo, "UNDECIDED", "not measured in this run")
    ranges = [(*_range(s, slo.metric), s) for s in rows]
    lo, hi = max(r[0] for r in ranges), max(r[1] for r in ranges)
    status = _decide(slo.op, lo, hi, slo.limit)
    # Name the class that decides: the highest lower end if the limit is broken, else the highest upper end.
    worst = max(ranges, key=lambda r: (r[0], r[1]) if status == "FAIL" else (r[1], r[0]))
    detail = f"{worst[2].probe_class}: {_show(slo.metric, worst[0], worst[1])}"
    if status == "UNDECIDED" and slo.metric in PERCENTILES and worst[0] > 0:
        detail += (", then it ran out of questions" if worst[2].cut_short else
                   ", and nobody watched longer. Raise --max-wait")
    return SloResult(slo, status, detail)


def check_slos(slos: Sequence[Slo], stats: Sequence[ClassStats]) -> list[SloResult]:
    return [check_slo(s, stats) for s in slos]


def longest_limit(slos: Sequence[Slo]) -> float:
    """The longest duration any rule mentions: a run must watch longer than this to decide it."""
    return max((s.limit for s in slos if s.metric in PERCENTILES), default=0.0)
