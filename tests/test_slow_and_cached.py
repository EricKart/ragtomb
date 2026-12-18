"""Two kinds of target that used to defeat a trial: an index that lags for a long time, and an app that
caches "I don't know"."""

from __future__ import annotations

import json
import time

import anyio
import httpx
import pytest
from test_layers import TC, LayeredTarget, trial_for

from ragtomb.events import read_events
from ragtomb.trial import TrialConfig, stretched_gap


def config(**kw) -> TrialConfig:
    return TrialConfig(**{**TC.__dict__, **kw})


# ---------- a slow index ----------


def test_stretched_gaps_land_on_the_end():
    t = 20.0
    for left in range(5, 0, -1):
        t += stretched_gap(t, left, 540.0)
    assert t == pytest.approx(540.0)


def test_no_stretch_without_questions_or_time():
    assert stretched_gap(20, 0, 540) == 0 and stretched_gap(600, 3, 540) == 0


def slow_index(tmp_path, stretch_last):
    go, _ = trial_for(tmp_path, lag=2.6, exact_ttl=3.4, n_p3=14, tc=config(stretch_last=stretch_last))
    return anyio.run(go).outcomes


def test_slow_index_no_longer_uses_up_the_sensor(tmp_path):
    o = slow_index(tmp_path, stretch_last=5)
    assert o["P3"].status == "cleared" and o["P3"].layer == "retrieval"
    assert o["P3"].ttc_lo_s <= 2.6 <= o["P3"].ttc_s + 0.1  # coarser, and the interval says so
    assert o["P1"].layer == "exact_cache"


def test_without_stretching_it_does(tmp_path):
    """The old behaviour, so the test above can't pass for another reason."""
    o = slow_index(tmp_path, stretch_last=0)
    assert o["P3"].status == "inconclusive" and o["P1"].layer == "retrieval"


# ---------- an app that caches "I don't know" ----------


class MissCachingTarget(LayeredTarget):
    """Remembers every answer by question, misses too. Indexes a new document after `index_after` s."""

    def __init__(self, family, *, index_after=0.15, **kw) -> None:
        super().__init__(family, **kw)
        self.index_after, self.created, self.misses = index_after, 0.0, {}

    def _index(self, user, now):
        return super()._index(user, now) if now - self.created >= self.index_after else None

    def __call__(self, req: httpx.Request) -> httpx.Response:
        if req.method == "POST" and req.url.path == "/docs":
            self.created = time.monotonic()
        if req.url.path != "/ask":
            return super().__call__(req)
        q = json.loads(req.content)["question"]
        if q in self.misses:
            return self.misses[q]
        res = super().__call__(req)
        if not json.loads(res.content)["sources"]:
            self.misses[q] = httpx.Response(200, json=json.loads(res.content))
        return res


def miss_caching(tmp_path, n_wait=6, target=MissCachingTarget, **kw):
    go, t = trial_for(tmp_path, target, n_wait=n_wait, tc=config(index_timeout=1.0), **kw)
    return anyio.run(go), t, list(read_events(tmp_path / "r1" / "events.jsonl", kind="probe"))


def test_cached_misses_no_longer_hide_the_canary(tmp_path):
    r, _, probes = miss_caching(tmp_path)
    assert r.status == "ok", r.reason
    assert r.caches_misses
    exact = next(p["question"] for p in probes if p["probe_class"] == "P1")
    assert not any(p["question"] == exact for p in probes if p["phase"] in ("index_wait", "settle"))
    assert r.outcomes["P3"].ttc_lo_s <= 0.3 <= r.outcomes["P3"].ttc_s + 0.1


def test_the_exact_question_alone_would_be_spoiled(tmp_path):
    r, _, _ = miss_caching(tmp_path, n_wait=0)
    assert r.status == "inconclusive" and "ragtomb[embed]" in r.reason


def test_clean_p3_needs_different_questions_when_misses_are_cached(tmp_path):
    _, _, probes = miss_caching(tmp_path)
    final = [p for p in probes if p["probe_class"] == "P3" and p["verdict"] == "CLEAN"]
    assert len({p["question"] for p in final}) >= TC.k


class SplitAfterDelete(MissCachingTarget):
    """After the delete every other read comes from a stale replica."""

    n = 0

    def _index(self, user, now):
        self.n += 1
        if self.changed and self.n % 2:
            self.lag, lag = 0.0, self.lag
            try:
                return super()._index(user, now)
            finally:
                self.lag = lag
        return super()._index(user, now)


def test_one_lucky_cached_clean_is_not_taken_for_a_clean_index(tmp_path):
    r, _, _ = miss_caching(tmp_path, target=SplitAfterDelete, lag=0.8, n_p3=24)
    assert r.outcomes["P3"].leaks and r.outcomes["P3"].ttc_s > 0.5


def test_an_ordinary_app_is_not_accused(tmp_path):
    class Late(MissCachingTarget):
        def __call__(self, req):
            self.misses.clear()
            return super().__call__(req)

    r, _, _ = miss_caching(tmp_path, target=Late)
    assert r.status == "ok" and not r.caches_misses
