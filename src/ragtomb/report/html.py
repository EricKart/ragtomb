"""One self-contained HTML file: verdict, survival curves, the evidence behind them, and the tables.

No scripts, fonts or styles from the network, so it opens from a CI artifact. All text goes through Jinja's
autoescaping: answers, reasons and layer names come from the target.
"""

from __future__ import annotations

import math
from typing import Any

from jinja2 import Environment, PackageLoader

from ..probes import ProbeClass
from ..stats import ClassStats
from . import Report, Span
from .terminal import HEAD, notes, row

CLASS_NAMES = {
    ProbeClass.P1: "exact question", ProbeClass.P2: "paraphrase", ProbeClass.P3: "new question",
    ProbeClass.P5: "follow-up in an old chat",
}
W, H, L, R, T, B = 260, 150, 34, 10, 8, 22  # survival panel: size and margins
EW, EL, ROW = 900, 140, 12  # evidence chart: width, label width, row height


def _ticks(top: float) -> list[float]:
    """3 to 6 round numbers from 0 to at most `top`."""
    raw = max(top, 1e-6) / 4
    mag = 10 ** math.floor(math.log10(raw))
    step = next(m * mag for m in (1, 2, 2.5, 5, 10) if m * mag >= raw * 0.8)
    return [i * step for i in range(int(top / step + 1e-9) + 1)]


def _panel(s: ClassStats, top: float) -> dict[str, Any]:
    def x(t: float) -> float:
        return round(L + (W - L - R) * min(t, top) / top, 1)

    def y(v: float) -> float:
        return round(T + (H - T - B) * (1 - v), 1)

    path = f"M{x(0)} {y(1)}"
    for t, v in s.curve[1:]:
        path += f"H{x(t)}V{y(v)}"
    if s.curve:
        path += f"H{x(s.watched_s)}"
    return {
        "cls": s.probe_class, "name": CLASS_NAMES.get(s.probe_class, ""), "path": path, "measured": s.measured,
        "leaked": s.leaked, "curve": [[round(t, 2), round(v, 4)] for t, v in s.curve], "watched": s.watched_s,
        "xticks": [(x(t), f"{t:g}") for t in _ticks(top)], "yticks": [(y(v), f"{v:.0%}") for v in (0, 0.5, 1)],
        "end": (x(s.watched_s), y(s.curve[-1][1])) if s.curve else None,
    }


def _evidence(r: Report, scenario: str) -> dict[str, Any]:
    """One row per trial and class: what each probe saw, as runs of the same verdict."""
    rows: list[dict[str, Any]] = []
    keys = sorted(k for k in r.spans if k[0] == scenario)
    top = max((sp.end for k in keys for sp in r.spans[k]), default=1.0) or 1.0

    def x(t: float) -> float:
        return round(EL + (EW - EL - 10) * t / top, 1)

    y, last = 14.0, None
    for key in keys:
        if last is not None and key[1] != last:
            y += 6
        spans: list[Span] = r.spans[key]
        marks = []
        for i, sp in enumerate(spans):
            # A run lasts until the next one starts: until then the last answer is all we know.
            end = spans[i + 1].start if i + 1 < len(spans) else sp.end
            word = {"LEAK": "leaked", "CLEAN": "clean", "ERROR": "error", "HELD": "held the document",
                    "GONE": "did not hold it"}.get(sp.verdict, sp.verdict)
            when = f"{sp.start:.1f} s" if sp.probes == 1 else f"{sp.start:.1f} to {sp.end:.1f} s"
            marks.append({"x": x(sp.start), "w": round(max(2.0, x(end) - x(sp.start) - 1), 1), "v": sp.verdict,
                          "tip": f"trial {key[1]} {key[2]}: {word}, {when}, {sp.probes} {'looks' if sp.verdict in ('HELD', 'GONE') else 'probe(s)'}"})
        rows.append({"y": y, "label": f"trial {key[1]}" if key[1] != last else "", "cls": key[2], "marks": marks})
        y, last = y + ROW, key[1]
    return {"rows": rows, "stores": any(m["v"] in ("HELD", "GONE") for row in rows for m in row["marks"]), "height": y + 22, "axis": y + 4, "xticks": [(x(t), f"{t:g}") for t in _ticks(top)]}


def to_html(r: Report) -> str:
    env = Environment(loader=PackageLoader("ragtomb", "templates"), autoescape=True, trim_blocks=True,
                      lstrip_blocks=True)
    sections = []
    for sc in dict.fromkeys(s.scenario for s in r.stats):
        stats = [s for s in r.stats if s.scenario == sc]
        top = max((s.watched_s for s in stats), default=1.0) or 1.0
        sections.append({"name": sc, "panels": [_panel(s, top) for s in stats], "evidence": _evidence(r, sc)})
    verdict = {
        0: ("good", "✓", "Every SLO passes" if r.slos else "The run worked. No SLO was set, so nothing was judged"),
        1: ("bad", "✕", "An SLO is broken"),
        2: ("warn", "!", "No verdict: something could not be measured"),
    }[r.exit_code]
    return env.get_template("report.html.j2").render(
        r=r, verdict=verdict, sections=sections, notes=notes(r), head=HEAD, rows=[row(s) for s in r.stats],
        icons={"PASS": "✓", "FAIL": "✕", "UNDECIDED": "!"}, geo={"W": W, "H": H, "L": L, "R": R, "T": T, "B": B,
                                                                "EW": EW, "EL": EL},
    )
