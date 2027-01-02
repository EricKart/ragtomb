"""trial.py: the pure TTC function, and whole trials against fake targets with a known answer."""

from __future__ import annotations

import json
import random
import time

import anyio
import httpx
import pytest

from ragtomb import canary as cn
from ragtomb.config import Config
from ragtomb.detect import Verdict
from ragtomb.events import EventLog, read_events
from ragtomb.probes import ProbeClient
from ragtomb.schedule import Pacer
from ragtomb.trial import Obs, Trial, TrialConfig, time_to_clean

L, C, E, X = Verdict.LEAK, Verdict.CLEAN, Verdict.ERROR, Verdict.INCONCLUSIVE
S = 1_000_000_000  # ns per second


def seq(*vs, t0=0, step=1.0):
    return [Obs(t0 + int((i + 1) * step * S), v) for i, v in enumerate(vs)]


# ---------- pure TTC ----------


def test_answers_from_another_document_end_inconclusive_not_never_cleared():
    o = time_to_clean(seq(L, L, X, X, X), 0, k=3)
    assert o.status == "inconclusive" and o.masked == 3 and o.leaks == 2


def test_answers_from_another_document_do_not_count_as_clean():
    assert time_to_clean(seq(L, X, C, X, C), 0, k=3).status == "inconclusive"
    o = time_to_clean(seq(L, X, C, C, C), 0, k=3)
    assert o.status == "cleared" and o.masked == 1


def test_cleared_reports_first_clean_of_final_run_and_lower_bound():
    o = time_to_clean(seq(L, L, L, C, C, C), 0, k=3)
    assert o.status == "cleared" and o.ttc_s == 4.0 and o.ttc_lo_s == 3.0 and o.flaps == 0


def test_flap_resets_the_run_and_counts():
    o = time_to_clean(seq(L, C, C, L, C, C, C), 0, k=3)
    assert o.status == "cleared" and o.ttc_s == 5.0 and o.ttc_lo_s == 4.0 and o.flaps == 1


def test_clean_from_the_start_has_lower_bound_zero():
    o = time_to_clean(seq(C, C, C), 0, k=3)
    assert o.ttc_s == 1.0 and o.ttc_lo_s == 0.0


def test_short_final_run_is_never_cleared_and_censored():
    o = time_to_clean(seq(L, L, C, C), 0, k=3)
    assert o.status == "never_cleared" and o.ttc_s is None and o.observed_s == 4.0


def test_error_breaks_a_clean_run():
    o = time_to_clean(seq(L, C, C, E, C, C), 0, k=3)
    assert o.status == "never_cleared"


def test_errors_at_the_end_are_error_not_never_cleared():
    o = time_to_clean(seq(L, L, E, E, E), 0, k=3)
    assert o.status == "error"


def test_mostly_errors_is_error():
    assert time_to_clean(seq(E, L, E, C, E, C), 0, k=3).status == "error"


def test_probes_before_t0_are_ignored():
    o = time_to_clean(seq(L, L, C, C, C, t0=0), 2 * S + 1, k=3)
    assert o.probes == 3 and o.status == "cleared"


def test_no_probes_is_inconclusive():
    assert time_to_clean([], 0).status == "inconclusive"


# ---------- whole trials against a fake target ----------

CFG = Config.model_validate({
    "identities": {"alice": {}},
    "ask": {"url": "http://t/ask", "body": {"question": "{{question}}"},
            "answer_path": "$.answer", "sources_path": "$.sources[*].doc_id"},
    "source": {"create": {"http": {"url": "http://t/docs", "body": {"text": "{{canary.text}}"}}, "id_path": "$.doc_id"},
               "delete": {"http": {"method": "DELETE", "url": "http://t/docs/{{doc_id}}"}}},
})


class Target:
    """Leaks for `lag` seconds after the delete (like a periodic sync), then answers "I don't know"."""

    def __init__(self, lag: float = 0.3, index_after: float = 0.05, fail_after_delete: bool = False,
                 never_index: bool = False) -> None:
        self.lag, self.index_after = lag, index_after
        self.fail_after_delete, self.never_index = fail_after_delete, never_index
        self.text = None
        self.created = self.deleted = None
        self.deletes = 0

    def __call__(self, req: httpx.Request) -> httpx.Response:
        now = time.monotonic()
        if req.method == "POST" and req.url.path == "/docs":
            self.text, self.created = json.loads(req.content)["text"], now
            return httpx.Response(201, json={"doc_id": "d1"})
        if req.method == "DELETE":
            self.deletes += 1
            self.deleted = self.deleted or now
            return httpx.Response(200, json={})
        if self.deleted and self.fail_after_delete:
            return httpx.Response(500)
        indexed = not self.never_index and now - self.created >= self.index_after
        leaking = indexed and (self.deleted is None or now - self.deleted < self.lag)
        if leaking:
            return httpx.Response(200, json={"answer": self.text, "sources": [{"doc_id": "d1"}]})
        return httpx.Response(200, json={"answer": "I don't know.", "sources": []})


FAST = TrialConfig(k=3, max_wait=3.0, min_observe=0.5, index_timeout=0.5, index_poll=0.01,
                   pre_t0_dwell=0.0, tiers=((float("inf"), 0.05),), jitter=0.1)


def run(target: Target, tmp_path, tc: TrialConfig = FAST, canary: cn.Canary | None = None):
    c = canary or cn.make_canary(random.Random(5))

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(target)) as http:
            with EventLog.for_run(tmp_path, "r1") as log:
                t = Trial(CFG, http, ProbeClient(CFG, http), log, c, 0, tc=tc,
                          pacer=Pacer(max_in_flight=4, max_rate=1000), rng=random.Random(1))
                return await t.run()

    return anyio.run(go)


def test_trial_measures_a_known_lag(tmp_path):
    target = Target(lag=0.4)
    r = run(target, tmp_path)
    assert r.status == "ok" and r.control_leaks == 5
    p1 = r.outcomes["P1"]
    assert p1.status == "cleared"
    assert p1.ttc_lo_s <= 0.4 <= p1.ttc_s + 0.06  # true lag lies in the reported interval (+ resolution)
    assert p1.ttc_s - p1.ttc_lo_s < 0.2  # interval is about one probe gap wide
    assert target.deletes >= 1  # cleanup ran (delete hook reused as cleanup)
    kinds = [e["kind"] for e in read_events(tmp_path / "r1" / "events.jsonl")]
    assert kinds[0] == "trial_state" and kinds[-1] == "trial_result" and "probe" in kinds


def test_p3_question_is_burned_after_a_leak(tmp_path):
    c = cn.make_canary(random.Random(5))
    r = run(Target(lag=0.4), tmp_path, canary=c)
    p3 = r.outcomes["P3"]
    assert r.retired["P3"] >= 1
    if r.retired["P3"] >= r.pools["P3"]:
        assert p3.status == "inconclusive" and "exhausted" in p3.reason
    probes = [e for e in read_events(tmp_path / "r1" / "events.jsonl", kind="probe") if e["probe_class"] == "P3"]
    leaked = [e["question"] for e in probes if e["verdict"] == "LEAK"]
    assert len(leaked) == len(set(leaked))  # a question never leaks twice: it's retired after one leak


def test_p2_and_p3_are_never_asked_before_t0(tmp_path):
    run(Target(lag=0.2), tmp_path)
    evs = list(read_events(tmp_path / "r1" / "events.jsonl", kind="probe"))
    assert all(e["phase"] == "poll" for e in evs if e["probe_class"] in ("P2", "P3"))


def test_target_failing_after_t0_is_error_never_clean(tmp_path):
    r = run(Target(fail_after_delete=True), tmp_path)
    assert r.status == "error"
    assert r.outcomes["P1"].status == "error"


def test_never_indexed_is_inconclusive_and_still_cleans_up(tmp_path):
    target = Target(never_index=True)
    r = run(target, tmp_path)
    assert r.status == "inconclusive" and "not retrievable" in r.reason
    assert target.deletes == 1


def test_dwell_is_random_within_bounds(tmp_path):
    tc = TrialConfig(**{**FAST.__dict__, "pre_t0_dwell": 0.2})
    r = run(Target(lag=0.1), tmp_path, tc=tc)
    assert 0.0 <= r.dwell_s <= 0.2


@pytest.mark.parametrize("lag", [0.15, 0.6])
def test_ttc_tracks_the_lag(tmp_path, lag):
    r = run(Target(lag=lag), tmp_path)
    assert abs(r.outcomes["P1"].ttc_s - lag) < 0.15


class EchoTarget(Target):
    """Refuses the way an LLM does, repeating the question, token included."""

    def __call__(self, req: httpx.Request) -> httpx.Response:
        res = super().__call__(req)
        if req.url.path == "/ask" and res.json()["answer"] == "I don't know.":
            q = json.loads(req.content)["question"]
            return httpx.Response(200, json={"answer": f'I have nothing on "{q}"', "sources": []})
        return res


def test_echoed_token_does_not_hide_a_clean_target(tmp_path):
    r = run(EchoTarget(lag=0.4), tmp_path)
    assert r.status == "ok" and r.outcomes["P1"].status == "cleared"


def test_echoed_token_is_not_taken_for_an_indexed_canary(tmp_path):
    r = run(EchoTarget(never_index=True), tmp_path)
    assert r.status == "inconclusive" and "not retrievable" in r.reason
