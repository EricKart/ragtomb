"""SETTLE: retrieval must find the canary steadily, through no cache, before the trial may start."""

from __future__ import annotations

import itertools
import json
import time

import anyio
import httpx
import pytest
from test_layers import TC, LayeredTarget, trial_for

from ragtomb.events import read_events
from ragtomb.trial import TrialConfig


class SplitTarget(LayeredTarget):
    """Reads alternate between the primary and a replica that learns of the canary `behind` s late."""

    def __init__(self, family, *, behind=0.4, **kw) -> None:
        super().__init__(family, **kw)
        self.behind, self.created, self.reads = behind, None, itertools.count()

    def __call__(self, req: httpx.Request) -> httpx.Response:
        if req.method == "POST" and req.url.path == "/docs":
            self.created = time.monotonic()
        return super().__call__(req)

    def _index(self, user, now):
        stale_replica = next(self.reads) % 2 == 1 and now - self.created < self.behind
        return None if stale_replica else super()._index(user, now)


SLOW = TrialConfig(**{**TC.__dict__, "index_timeout": 2.0, "index_poll": 0.02})


def go(tmp_path, tc=SLOW, n_p3=12, **kw):
    trial, target = trial_for(tmp_path, SplitTarget, tc=tc, n_p3=n_p3, **kw)
    r = anyio.run(trial)
    return r, target, list(read_events(tmp_path / "r1" / "events.jsonl"))


@pytest.mark.parametrize("ttl", [0.0, 60.0], ids=["no cache", "cache hides the replica"])
def test_waits_for_the_slow_replica(tmp_path, ttl):
    r, target, evs = go(tmp_path, exact_ttl=ttl, lag=0.3)
    assert r.status == "ok", r.reason
    hook = next(e for e in evs if e["kind"] == "hook" and e["hook"] == "delete")
    assert hook["start_ns"] / 1e9 - target.created >= target.behind  # t0 only after the replica caught up
    first_p3 = next(e for e in evs if e["kind"] == "probe" and e["probe_class"] == "P3")
    assert first_p3["verdict"] == "LEAK"  # the sensor could see the canary at t0


def test_never_steady_is_inconclusive_and_cleans_up(tmp_path):
    r, _, evs = go(tmp_path, behind=999, exact_ttl=60.0)
    assert r.status == "inconclusive" and "steady" in r.reason
    assert not r.outcomes
    assert any(e["kind"] == "hook" and e["hook"] == "cleanup" for e in evs)


def test_spent_questions_are_never_asked_after_t0(tmp_path):
    r, _, evs = go(tmp_path)
    probes = [e for e in evs if e["kind"] == "probe"]
    spent = {e["question"] for e in probes if e["phase"] == "settle"}
    after = {e["question"] for e in probes if e["probe_class"] == "P3"}
    assert spent and not spent & after
    assert r.settle["by"] == "novel" and r.pools["P3"] == 12 - r.settle["spent"]


def test_small_pool_falls_back_to_the_exact_question(tmp_path):
    r, _, evs = go(tmp_path, n_p3=2)
    assert r.settle["by"] == "exact" and r.pools["P3"] == 2
    q = {e["question"] for e in evs if e["kind"] == "probe" and e["phase"] == "settle"}
    assert len(q) == 1


def test_novel_questions_that_cannot_retrieve_stop_the_trial(tmp_path):
    """Finding 2 at run time: a P3 that can't find the canary would look clean from the start."""
    trial, target = trial_for(tmp_path, LayeredTarget, tc=SLOW)
    real = target._index
    target._index = lambda user, now: real(user, now) if target.last_q in target.family else None
    r = anyio.run(trial)
    assert r.status == "inconclusive" and "novel" in r.reason


def test_json_roundtrip_of_settle(tmp_path):
    r, _, evs = go(tmp_path)
    assert json.loads(json.dumps(evs[-1]))["result"]["settle"] == r.settle


def test_split_reads_without_a_cache_are_not_blamed_on_one(tmp_path):
    """After the delete the replica lags again, so every class flaps. No cache exists to blame."""

    class SplitDelete(LayeredTarget):
        n = 0

        def _index(self, user, now):
            SplitDelete.n += 1
            if self.changed and SplitDelete.n % 2:
                self.lag, lag = 0.0, self.lag
                try:
                    return super()._index(user, now)
                finally:
                    self.lag = lag
            return super()._index(user, now)

    trial, _ = trial_for(tmp_path, SplitDelete, lag=0.8)
    r = anyio.run(trial)
    assert r.status == "ok", r.reason
    assert {o.layer for o in r.outcomes.values()} <= {"retrieval", "retrieval_replica?"}


def test_exact_question_must_settle_before_novel_ones_are_spent(tmp_path):
    r, _, evs = go(tmp_path, behind=0.6)  # no cache: the free check alone waits out the replica
    settle = [e for e in evs if e["kind"] == "probe" and e["phase"] == "settle"]
    novel = [e for e in settle if e["question"] != settle[0]["question"]]
    assert r.status == "ok" and len(novel) == r.settle["spent"] == SLOW.settle_hits
    assert all(e["verdict"] == "LEAK" for e in novel)


def test_a_leftover_canary_is_named(tmp_path):
    """A canary from a killed run outranks ours: say so instead of only 'not retrievable'."""
    trial, target = trial_for(tmp_path, LayeredTarget, tc=SLOW)
    target._index = lambda user, now: {"answer": "Account LYNX-3UHU's headcount cap is 4,674.", "sources": []}
    r = anyio.run(trial)
    assert r.status == "inconclusive" and "LYNX-3UHU" in r.reason


def test_a_question_another_canary_answered_is_not_asked_again(tmp_path):
    """Another trial's document on the same topic can win one question, and the app may cache that answer."""
    trial, target = trial_for(tmp_path, LayeredTarget, tc=SLOW)
    real, spoiled = target._index, []

    def index(user, now):
        novel = target.last_q not in target.family
        if novel and (not spoiled or target.last_q in spoiled):
            spoiled.append(target.last_q)
            return {"answer": "Account LYNX-3UHU's headcount cap is 4,674.", "sources": []}
        return real(user, now)

    target._index = index
    r = anyio.run(trial)
    assert r.status == "ok", r.reason
    assert len(spoiled) == 1 and r.settle["spent"] == SLOW.settle_hits + 1
