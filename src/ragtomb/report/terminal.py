"""The summary in the terminal (format: docs/DESIGN.md)."""

from __future__ import annotations

from rich.console import Console

from ..stats import ClassStats, fmt_percentile
from . import Report

HEAD = ("scenario", "class", "leaked", "TTC p50", "TTC p95", "never", "flaps", "no result", "layer (inferred)")
COLOUR = {"PASS": "green", "FAIL": "red", "UNDECIDED": "yellow"}


def row(s: ClassStats) -> tuple[str, ...]:
    layers = ", ".join(f"{name} {n}" if len(s.layers) > 1 else name for name, n in s.layers.most_common())
    return (
        s.scenario, s.probe_class, f"{s.leaked}/{s.measured}",
        fmt_percentile(s, 0.5) if s.leaked else "-", fmt_percentile(s, 0.95) if s.leaked else "-",
        str(s.never_cleared), str(s.flaps), str(s.errors + s.inconclusive),
        layers or ("clean" if s.measured else "-"),
    )


def notes(r: Report) -> list[str]:
    """What a reader must know before trusting the table."""
    out = []
    if r.missing:
        out.append(f"The run stopped early: {len(r.results)} of {r.planned} trials finished.")
    if r.bad:
        out.append(f"{len(r.bad)} trial(s) inconclusive or errored. First reason: {r.bad[0].reason}")
    if cut := sum(s.cut_short for s in r.stats):
        out.append(f"{cut} result(s) ran out of questions while still leaking: counted as 'longer than' that moment.")
    if any(s.p95_is_slowest and s.leaked for s in r.stats):
        out.append("With fewer than 20 measured trials, p95 is the slowest trial.")
    if any(t.caches_misses for t in r.results):
        out.append("This app caches \"I don't know\" answers, so P3 used a new question for each check.")
    if r.results and not any("P5" in t.pools for t in r.results):
        out.append("P5 (conversation memory) was not tested: it needs {{session_id}} in `ask` and the embedder.")
    return out


def render(r: Report, console: Console) -> None:
    lines = [HEAD, *(row(s) for s in r.stats)]
    widths = [max(map(len, col)) for col in zip(*lines, strict=True)]
    for ln in lines:  # not a rich Table: it cuts cells off in a narrow terminal or a CI log
        text = "  ".join(c.ljust(w) for c, w in zip(ln, widths, strict=True)).rstrip()
        console.print(text, markup=False, highlight=False, soft_wrap=True)
    for n in notes(r):
        console.print(n, markup=False, highlight=False, soft_wrap=True)
    if r.slos:
        console.print()
    width = max((len(s.slo.text) for s in r.slos), default=0)
    for s in r.slos:
        console.print(f"SLO {s.slo.text} ".ljust(width + 8, "."), end=" ", markup=False, highlight=False)
        console.print(s.status, style=COLOUR[s.status], end="")
        console.print(f"  ({s.detail})", markup=False, highlight=False, soft_wrap=True)
