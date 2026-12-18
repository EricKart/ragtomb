"""Reports rebuilt from events.jsonl: terminal, HTML, JSON and JUnit. Nothing here probes the target.

Exit code of a run (DESIGN.md):
    1  an SLO is broken. This holds even if another trial was inconclusive: the leak was still measured.
    2  nothing is broken, but something is unknown: a bad or missing trial, or an undecided SLO.
    0  every planned trial worked and every SLO passes.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from ..events import read_events
from ..slo import SloResult, check_slos, parse_slos
from ..stats import ClassStats, load_results, summarise
from ..trial import TrialResult


@dataclass(frozen=True)
class Span:
    """Consecutive probes of one class with the same verdict. Times are seconds after t0."""

    start: float
    end: float
    verdict: str
    probes: int


@dataclass
class Report:
    run_id: str
    started: str  # UTC, for humans
    target: str
    planned: int | None  # trials the run meant to do; None if the log doesn't say
    max_wait: float | None
    results: list[TrialResult]
    stats: list[ClassStats]
    slos: list[SloResult]
    spans: dict[tuple[str, int, str], list[Span]] = field(default_factory=dict)  # (scenario, trial, class)

    @property
    def bad(self) -> list[TrialResult]:
        return [r for r in self.results if r.status != "ok"]

    @property
    def looked_inside(self) -> bool:
        return any(held for r in self.results for held in r.stores.values())

    @property
    def missing(self) -> int:
        return max(0, (self.planned or 0) - len(self.results))

    @property
    def exit_code(self) -> int:
        if any(s.status == "FAIL" for s in self.slos):
            return 1
        unknown = self.bad or self.missing or not self.results or any(s.status != "PASS" for s in self.slos)
        return 2 if unknown else 0


def _safe_url(url: str) -> str:
    """Scheme, host and path only: a query string or user info may hold a key."""
    u = urlsplit(url)
    return f"{u.scheme}://{u.netloc.rpartition('@')[2]}{u.path}" if u.netloc else url


def _spans(events: list[dict[str, Any]]) -> dict[tuple[str, int, str], list[Span]]:
    probes: dict[tuple[str, int, str], list[tuple[float, str]]] = {}
    for e in events:
        if e["kind"] == "probe" and e.get("phase") == "poll" and "scenario" in e:
            probes.setdefault((e["scenario"], e["trial"], e["probe_class"]), []).append((e["t_rel_s"], e["verdict"]))
        elif e["kind"] == "whitebox" and e.get("phase") == "poll":
            probes.setdefault((e["scenario"], e["trial"], e["store"]), []).append(
                (e["t_rel_s"], "HELD" if e["held"] else "GONE"))
    out: dict[tuple[str, int, str], list[Span]] = {}
    for key, seq in probes.items():
        spans = out[key] = []
        for t, v in sorted(seq):
            if spans and spans[-1].verdict == v:
                spans[-1] = Span(spans[-1].start, t, v, spans[-1].probes + 1)
            else:
                spans.append(Span(t, t, v, 1))
    return out


def load_report(path: str | Path, slo: str | None = None) -> Report:
    """Build everything from one events.jsonl. `slo` replaces the rules the run was started with."""
    events = list(read_events(path))
    if not events:
        raise ValueError(f"{path} is empty")
    start = next((e for e in events if e["kind"] == "run_start"), {})
    results = load_results(path)
    stats = summarise(results)
    rules = slo if slo is not None else start.get("slo")
    planned = start["trials"] * len(start["scenarios"]) if start else None
    return Report(
        run_id=events[0]["run_id"], started=events[0]["wall"][:16].replace("T", " "),
        target=_safe_url(str(start.get("config", {}).get("ask", {}).get("url", "unknown"))), planned=planned,
        max_wait=start.get("tc", {}).get("max_wait"), results=results, stats=stats,
        slos=check_slos(parse_slos(rules), stats), spans=_spans(events),
    )


def to_dict(r: Report) -> dict[str, Any]:
    """The JSON report. `null` percentile: not reached within watched_s."""
    return {
        "run_id": r.run_id, "started": r.started, "target": r.target, "exit_code": r.exit_code,
        "trials": {"planned": r.planned, "finished": len(r.results), "ok": len(r.results) - len(r.bad)},
        "slos": [{"rule": s.slo.text, "status": s.status, "detail": s.detail} for s in r.slos],
        "classes": [{**asdict(s), "layers": dict(s.layers), "measured": s.measured} for s in r.stats],
        "bad_trials": [{"scenario": t.scenario, "trial": t.trial, "status": t.status, "reason": t.reason}
                       for t in r.bad],
    }
