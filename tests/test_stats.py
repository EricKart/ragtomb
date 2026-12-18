"""stats.py: survival curve, percentiles and counts, checked against values worked out by hand."""

from __future__ import annotations

import math
import random

import pytest

from ragtomb.events import EventLog
from ragtomb.stats import (
    ClassStats,
    Duration,
    class_stats,
    fmt_percentile,
    load_results,
    percentile,
    summarise,
    survival_curve,
)
from ragtomb.trial import ClassOutcome, TrialResult


def ds(*xs):
    """4 -> cleared at 4 s; ">10" -> still leaking at 10 s."""
    return [Duration(float(x[1:]), True) if isinstance(x, str) else Duration(float(x)) for x in xs]


def cleared(t, lo=None, leaks=1, **kw):
    return ClassOutcome("cleared", ttc_s=t, ttc_lo_s=lo, observed_s=t + 30, leaks=leaks, layer=kw.pop("layer", "retrieval"), **kw)


def never(t, **kw):
    return ClassOutcome("never_cleared", observed_s=t, leaks=5, layer=kw.pop("layer", "exact_cache"), **kw)


def trial(o=None, status="ok", scenario="delete", pc="P1", pools=None):
    return TrialResult(0, scenario, status, outcomes={pc: o} if o else {}, pools={pc: 1} if pools is None else pools)


def stats(*outcomes):
    return class_stats("delete", "P1", [trial(o) for o in outcomes])


# ---------- the curve ----------


def test_worked_example():
    c = survival_curve(ds(4, 8, ">10", 12, ">60"))
    assert [t for t, _ in c] == [0, 4, 8, 12]
    assert [s for _, s in c] == pytest.approx([1, 0.8, 0.6, 0.3])
    assert percentile(c, 0.5) == 12 and percentile(c, 0.95) is None


def test_without_censoring_it_is_the_plain_percentile():
    rng = random.Random(3)
    for n in (1, 2, 7, 19, 20, 21, 100):
        xs = sorted(rng.uniform(0, 60) for _ in range(n))
        c = survival_curve(ds(*xs))
        for p in (0.5, 0.95):
            assert percentile(c, p) == xs[math.ceil(round(p * n, 9)) - 1]
        assert c[-1][1] == pytest.approx(0, abs=1e-12)


def test_everything_censored_never_drops():
    c = survival_curve(ds(">60", ">60", ">45"))
    assert c == [(0, 1)] and percentile(c, 0.5) is None


def test_empty():
    assert survival_curve([]) == [(0, 1)]


def test_tie_counts_the_clear_before_the_censoring():
    assert survival_curve(ds(10, ">10"))[-1] == (10, 0.5)  # the censored trial was still watched at 10


def test_order_of_input_does_not_matter():
    xs = ds(4, 8, ">10", 12, 12, ">60")
    assert survival_curve(xs) == survival_curve(xs[::-1])


def test_dropping_censored_trials_would_flatter_the_target():
    every, kept = ds(5, 6, 7, ">60", ">60", ">60"), ds(5, 6, 7)
    assert percentile(survival_curve(kept), 0.95) == 7
    assert percentile(survival_curve(every), 0.95) is None


# ---------- one class ----------


def test_counts_layers_and_percentiles():
    s = stats(cleared(4, 3, flaps=2), cleared(8, 7), never(60), never(61, source_only=3))
    assert (s.trials, s.leaked, s.cleared, s.never_cleared, s.flaps, s.source_only) == (4, 4, 2, 2, 2, 3)
    assert s.layers == {"retrieval": 2, "exact_cache": 2}
    assert s.p50 == 8 and s.p95 is None and s.watched_s == 61


def test_errors_and_inconclusive_are_counted_but_not_in_the_curve():
    s = class_stats("delete", "P1", [
        trial(cleared(5)), trial(ClassOutcome("error")), trial(ClassOutcome("inconclusive")),
        trial(status="error"), trial(status="inconclusive"),
    ])
    assert (s.trials, s.measured, s.errors, s.inconclusive) == (5, 1, 2, 2)
    assert s.p50 == 5 and s.curve == [(0, 1), (5, 0)]


def test_running_out_of_questions_while_leaking_is_kept_as_longer_than():
    """The slowest trials are the ones that run out. Dropping this one would report p95 = 10 s."""
    ran_out = ClassOutcome("inconclusive", observed_s=47, leaks=12, layer="retrieval")
    s = stats(cleared(8), cleared(10), ran_out)
    assert (s.measured, s.leaked, s.cut_short, s.inconclusive, s.never_cleared) == (3, 3, 1, 0, 0)
    assert s.p50 == 10 and s.p95 is None and fmt_percentile(s, 0.95) == "> 47 s"


def test_failed_control_discards_the_outcomes_it_came_with():
    """Revoke: bob lost access too. P1 looks clean, but only because the app is broken."""
    s = class_stats("revoke", "P1", [trial(cleared(0.1), status="inconclusive", scenario="revoke")])
    assert s.measured == 0 and s.inconclusive == 1


def test_one_errored_class_does_not_discard_the_others():
    r = TrialResult(0, "delete", "error", outcomes={"P1": cleared(5), "P2": ClassOutcome("error")}, pools={"P1": 1, "P2": 1})
    assert class_stats("delete", "P1", [r]).cleared == 1 and class_stats("delete", "P2", [r]).errors == 1


def test_a_clean_trial_is_measured_but_not_leaked():
    s = stats(cleared(0.05, 0.0, leaks=0, layer="clean"))
    assert s.measured == 1 and s.leaked == 0 and not s.layers


def test_lower_bound_shows_a_late_error():
    s = stats(cleared(9.5, 8.9), cleared(10, 9.4), cleared(28.4, 9.0))  # the last: ERROR at 27 s
    assert s.p95 == 28.4 and s.p95_lo == 9.4
    assert fmt_percentile(s, 0.95) == "28.4 s (≥ 9.4)" and fmt_percentile(s, 0.5) == "10.0 s"


def test_lower_bound_never_exceeds_the_point():
    rng = random.Random(1)
    for _ in range(500):
        os = []
        for _ in range(rng.randint(1, 8)):
            t = rng.randint(1, 30)
            os.append(never(t) if rng.random() < 0.4 else cleared(t, rng.randint(0, t)))
        s = stats(*os)
        for v, lo in ((s.p50, s.p50_lo), (s.p95, s.p95_lo)):
            assert (v is None) == (lo is None) and (v is None or lo <= v)


@pytest.mark.parametrize("n, slowest", [(1, True), (19, True), (20, False)])
def test_p95_needs_twenty_trials(n, slowest):
    s = stats(*(cleared(float(i + 1)) for i in range(n)))
    assert s.p95_is_slowest is slowest and (s.p95 == s.watched_s) is slowest


def test_format():
    assert fmt_percentile(ClassStats("delete", "P1"), 0.5) == "-"
    assert fmt_percentile(stats(never(60.9)), 0.95) == "> 60 s"


# ---------- all classes, and the event log ----------


def test_summarise_groups_by_scenario_and_skips_classes_that_did_not_run():
    rs = [
        TrialResult(0, "delete", "ok", outcomes={"P1": cleared(5), "P3": cleared(4)}, pools={"P1": 1, "P3": 9}),
        TrialResult(0, "revoke", "ok", outcomes={"P1": never(60)}, pools={"P1": 1}),
        TrialResult(1, "delete", "inconclusive", pools={"P1": 1, "P3": 9, "P5": 8}),
    ]
    got = {(s.scenario, s.probe_class): (s.trials, s.measured) for s in summarise(rs)}
    assert got == {("delete", "P1"): (2, 1), ("delete", "P3"): (2, 1), ("delete", "P5"): (1, 0), ("revoke", "P1"): (1, 1)}
    assert summarise([]) == []


def test_rebuilt_from_the_event_log(tmp_path):
    rs = [trial(cleared(4, 3, flaps=1)), trial(never(60)), trial(status="inconclusive")]
    with EventLog.for_run(tmp_path, "r") as log:
        for r in rs:
            log.write("trial_result", trial=r.trial, result=r)
    assert summarise(load_results(tmp_path / "r" / "events.jsonl")) == summarise(rs)


def test_summary_lines_are_never_cut_off():
    import io

    from rich.console import Console

    from ragtomb.report import Report
    from ragtomb.report.terminal import render

    rs = [trial(never(60, layer="exact_or_semantic_cache")), trial(cleared(5))]
    buf = io.StringIO()
    render(Report("r", "", "t", None, None, rs, summarise(rs), []), Console(file=buf, width=40))
    out = buf.getvalue()
    assert "exact_or_semantic_cache 1, retrieval 1" in out and "> 60 s" in out and "slowest" in out
