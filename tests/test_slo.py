"""slo.py: reading the rules, and never calling an unknown a pass."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from ragtomb.config import Run
from ragtomb.slo import check_slo, longest_limit, parse_slos
from ragtomb.stats import ClassStats, class_stats
from ragtomb.trial import ClassOutcome, TrialResult


def cls(pc: str, *outcomes: ClassOutcome, scenario="delete") -> ClassStats:
    return class_stats(scenario, pc, [TrialResult(i, scenario, "ok", outcomes={pc: o}, pools={pc: 1})
                                      for i, o in enumerate(outcomes)])


def cleared(t):
    return ClassOutcome("cleared", ttc_s=t, ttc_lo_s=t, observed_s=t, leaks=int(t > 0))


def never(t):
    return ClassOutcome("never_cleared", observed_s=t, leaks=9)


def ran_out(t):
    return ClassOutcome("inconclusive", observed_s=t, leaks=9)


def verdict(rule: str, *stats: ClassStats) -> str:
    return check_slo(parse_slos(rule)[0], stats).status


def test_reads_the_design_doc_example():
    a, b = parse_slos("delete.p95 < 60s, revoke.never_cleared == 0")
    assert (a.scenario, a.probe_class, a.metric, a.op, a.limit) == ("delete", None, "p95", "<", 60.0)
    assert (b.scenario, b.metric, b.op, b.limit) == ("revoke", "never_cleared", "==", 0.0)
    assert parse_slos("delete.P3.p50 <= 2m")[0].limit == 120 and parse_slos("") == parse_slos(None) == []
    assert longest_limit([a, b]) == 60


@pytest.mark.parametrize("rule", ["delete.p99 < 60s", "delte.p95 < 60s", "delete.p95 > 60s", "delete.p95 == 60s",
                                  "delete.never_cleared == 0s", "delete.p95 < soon", "delete.p95 < 60s; x"])
def test_a_rule_it_cannot_read_is_refused_by_the_config(rule):
    with pytest.raises(ValidationError):
        Run(slo=rule)


def test_pass_and_fail():
    s = cls("P1", cleared(5), cleared(20))
    assert verdict("delete.p95 < 60s", s) == "PASS"
    assert verdict("delete.p95 < 20s", s) == "FAIL" and verdict("delete.p95 <= 20s", s) == "PASS"
    assert verdict("delete.leaked == 0", s) == "FAIL" and verdict("delete.leaked == 0", cls("P1", cleared(0))) == "PASS"


def test_the_worst_class_decides():
    fast, slow = cls("P1", cleared(2)), cls("P2", cleared(90))
    assert verdict("delete.p95 < 60s", fast, slow) == "FAIL"
    assert verdict("delete.P1.p95 < 60s", fast, slow) == "PASS"
    assert check_slo(parse_slos("delete.p95 < 60s")[0], [fast, slow]).detail == "P2: 90.0 s"


def test_still_leaking_past_the_limit_fails_but_before_it_is_undecided():
    assert verdict("delete.p95 < 60s", cls("P1", never(70))) == "FAIL"
    assert verdict("delete.p95 < 60s", cls("P1", never(30))) == "UNDECIDED"


def test_running_out_of_questions_is_neither_cleared_nor_never_cleared():
    assert verdict("delete.never_cleared == 0", cls("P3", cleared(1), ran_out(10))) == "UNDECIDED"
    assert verdict("delete.never_cleared == 0", cls("P3", never(60), ran_out(10))) == "FAIL"


def test_nothing_measured_is_undecided():
    assert verdict("revoke.leaked == 0", cls("P1", cleared(0))) == "UNDECIDED"  # scenario was not run
    errors = cls("P1", ClassOutcome("error", errors=5))
    assert verdict("delete.p95 < 60s", errors) == verdict("delete.leaked == 0", errors) == "UNDECIDED"
    assert verdict("delete.leaked == 0", errors, cls("P2", cleared(0))) == "UNDECIDED"  # one blind class is enough
    assert verdict("delete.leaked == 0", errors, cls("P2", cleared(3))) == "FAIL"  # but a known leak still fails
