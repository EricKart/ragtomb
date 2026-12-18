"""attribution.py: the black-box layer rules on hand-made timelines."""

from __future__ import annotations

from ragtomb.attribution import CLEAN, EITHER, EXACT, REPLICA, RETRIEVAL, SEMANTIC, UNKNOWN, TObs, attribute


def tl(spec: str, step: float = 1.0) -> list[TObs]:
    """'LLCC' -> LEAK at 1 s, LEAK at 2 s, CLEAN at 3 s, CLEAN at 4 s ('.' = no probe that tick)."""
    m = {"L": "LEAK", "C": "CLEAN", "E": "ERROR"}
    return [TObs((i + 1) * step, m[ch]) for i, ch in enumerate(spec) if ch != "."]


def test_exact_cache_p1_outlives_retrieval_while_p2_clean():
    a = attribute({"P1": tl("LLLLLLCCC"), "P2": tl("LLCCCCCCC"), "P3": tl("LLCCCCCCC")})
    assert a == {"P1": EXACT, "P2": RETRIEVAL, "P3": RETRIEVAL}


def test_semantic_cache_p2_outlives_retrieval():
    a = attribute({"P1": tl("LLLLLLLLL"), "P2": tl("LLLLLLLLL"), "P3": tl("LLCCCCCCC")})
    assert a["P2"] == SEMANTIC and a["P1"] == EITHER and a["P3"] == RETRIEVAL


def test_everything_clears_with_retrieval_means_retrieval():
    a = attribute({"P1": tl("LLLCCC"), "P2": tl("LLLCCC"), "P3": tl("LLLCCC")})
    assert set(a.values()) == {RETRIEVAL}


def test_clean_and_unknown():
    a = attribute({"P1": tl("CCC"), "P2": tl("EEE"), "P3": tl("CCC")})
    assert a == {"P1": CLEAN, "P2": UNKNOWN, "P3": CLEAN}


def test_p3_flap_suggests_replica():
    assert attribute({"P3": tl("LLCCLCCC")})["P3"] == REPLICA


def test_no_p3_verdict_is_no_evidence_of_a_cache():
    # P3 exhausted early (never saw CLEAN): P1 leaks can't be pinned on a cache.
    a = attribute({"P1": tl("LLLLLL"), "P3": tl("LL")})
    assert a["P1"] == RETRIEVAL


def test_p2_leak_served_by_retrieval_does_not_taint_p1():
    # P2's last leak (2 s) was while retrieval leaked; P1 leaks at 3 s, right after P3 turned clean,
    # before the next P2 probe. That stale P2 leak is no evidence of a semantic cache.
    a = attribute({"P1": tl("LLLLLCC"), "P2": tl("LL..CCC"), "P3": tl("LLCCCCC")})
    assert a["P1"] == EXACT and a["P2"] == RETRIEVAL


def test_uses_the_latest_p3_at_the_time_of_each_leak():
    # P1 leaks at 1-3 s; P3 turns clean at 4 s. No P1 leak happened after retrieval was clean.
    a = attribute({"P1": tl("LLLCCCC"), "P3": tl("LLLCCCC")})
    assert a["P1"] == RETRIEVAL


def test_flapping_retrieval_is_not_blamed_on_a_cache():
    # No cache: every class sees the same split between a fresh primary and a stale replica.
    a = attribute({"P1": tl("LCLLCLCCCC"), "P2": tl("LLCLLCCCCC"), "P3": tl("LCLCLCCCCC")})
    assert a == {"P1": REPLICA, "P2": REPLICA, "P3": REPLICA}


def test_cache_is_still_found_behind_flapping_retrieval():
    a = attribute({"P1": tl("LLLLLLLLLLLL"), "P2": tl("LLCLCCCCCCCC"), "P3": tl("LCLCCCCCCCCC")})
    assert a == {"P1": EXACT, "P2": REPLICA, "P3": REPLICA}


def test_flapping_that_never_steadies_is_no_evidence_of_a_cache():
    assert attribute({"P1": tl("LLLLLLLL"), "P3": tl("LCLCLCLC")})["P1"] == REPLICA


def test_a_leak_before_the_first_clean_p3_has_no_known_layer():
    """Seen live: P2 left 54 ms before the first P3. The index was already clean; the semantic cache answered."""
    p3 = [(0.31, "CLEAN"), (1.5, "CLEAN"), (2.5, "CLEAN")]
    a = attribute({"P2": [TObs(0.25, "LEAK"), TObs(1.4, "CLEAN")], "P3": [TObs(*x) for x in p3]})
    assert a["P2"] == UNKNOWN
    # One more leak after that CLEAN is evidence again.
    a = attribute({"P2": [TObs(0.25, "LEAK"), TObs(1.4, "LEAK")], "P3": [TObs(*x) for x in p3]})
    assert a["P2"] == SEMANTIC


def test_a_leak_before_the_first_leaking_p3_is_still_retrieval():
    a = attribute({"P2": [TObs(0.25, "LEAK")], "P3": [TObs(0.31, "LEAK"), TObs(1.5, "CLEAN")]})
    assert a["P2"] == RETRIEVAL


def test_a_failed_first_p3_is_no_evidence():
    a = attribute({"P2": [TObs(0.25, "LEAK")], "P3": [TObs(0.1, "ERROR"), TObs(1.5, "CLEAN")]})
    assert a["P2"] == UNKNOWN


def test_without_any_p3_verdict_the_layer_is_unknown():
    for p3 in ([], [TObs(0.1, "ERROR"), TObs(1.0, "ERROR")]):
        assert attribute({"P1": tl("LLL"), "P3": p3})["P1"] == UNKNOWN
