"""Whole trials against a fake target with real layers: an exact cache, a "semantic" cache, an index
that lags, ACLs and updates. Checks attribution and the revoke and update scenarios end to end."""

from __future__ import annotations

import json
import random
import time

import anyio
import httpx

from ragtomb import canary as cn
from ragtomb.config import Config
from ragtomb.events import EventLog, read_events
from ragtomb.paraphrase import build_probe_sets
from ragtomb.probes import ProbeClient
from ragtomb.schedule import Pacer
from ragtomb.trial import Trial, TrialConfig

CFG = Config.model_validate({
    "identities": {"alice": {"headers": {"Authorization": "Bearer alice"}},
                   "bob": {"headers": {"Authorization": "Bearer bob"}}},
    "ask": {"url": "http://t/ask", "body": {"question": "{{question}}"},
            "answer_path": "$.answer", "sources_path": "$.sources[*].doc_id"},
    "source": {
        "create": {"http": {"url": "http://t/docs", "body": {"text": "{{canary.text}}"}}, "id_path": "$.doc_id"},
        "delete": {"http": {"method": "DELETE", "url": "http://t/docs/{{doc_id}}"}},
        "revoke": {"http": {"method": "POST", "url": "http://t/docs/{{doc_id}}/revoke", "body": {"user": "{{identity}}"}}},
        "update": {"http": {"method": "PUT", "url": "http://t/docs/{{doc_id}}", "body": {"text": "{{canary.updated_text}}"}}},
        "cleanup": {"http": {"method": "DELETE", "url": "http://t/docs/{{doc_id}}"}},
    },
})


class LayeredTarget:
    """exact cache -> semantic cache -> index, like the demo app. Caches store index answers.

    "Semantic" similarity is faked: a question is close to a cached one if both are in the same
    paraphrase family (the exact question and its P2 paraphrases). P3 questions are far from everything.
    """

    def __init__(self, family: set[str], *, lag=0.3, exact_ttl=0.0, sem_ttl=0.0) -> None:
        self.family, self.lag, self.exact_ttl, self.sem_ttl = family, lag, exact_ttl, sem_ttl
        self.text = self.changed = self.change = None
        self.acl = {"alice", "bob"}
        self.exact: dict[str, tuple[float, dict]] = {}
        self.sem: list[tuple[float, str, dict]] = []
        self.served: list[tuple[str, str]] = []  # (question, layer) for leaking answers

    def _index(self, user: str, now: float) -> dict | None:
        if self.text is None:
            return None
        lagging = self.changed is not None and now - self.changed < self.lag
        if self.change == "delete" and not lagging:
            return None
        if self.change == "revoke" and not lagging and user == "alice":
            return None
        text = self.text
        if self.change == "update" and not lagging:
            text = self.new_text
        return {"answer": text, "sources": [{"doc_id": "d1"}]}

    def __call__(self, req: httpx.Request) -> httpx.Response:
        now = time.monotonic()
        if req.method == "POST" and req.url.path == "/docs":
            self.text = json.loads(req.content)["text"]
            return httpx.Response(201, json={"doc_id": "d1"})
        if req.url.path.endswith("/revoke"):
            self.change, self.changed = "revoke", now
            return httpx.Response(200, json={})
        if req.method == "PUT":
            self.change, self.changed, self.new_text = "update", now, json.loads(req.content)["text"]
            return httpx.Response(200, json={})
        if req.method == "DELETE":
            if self.change is None:
                self.change, self.changed = "delete", now
            return httpx.Response(200, json={})
        user = req.headers["authorization"].split()[1]
        q = self.last_q = json.loads(req.content)["question"]
        if q in self.exact and now - self.exact[q][0] < self.exact_ttl:
            return self._ok(q, "exact_cache", self.exact[q][1])
        if q in self.family:
            for t, cq, res in self.sem:
                if cq in self.family and now - t < self.sem_ttl:
                    return self._ok(q, "semantic_cache", res)
        res = self._index(user, now)
        if res is None:
            return httpx.Response(200, json={"answer": "I don't know.", "sources": []})
        self.exact[q] = (now, res)
        self.sem.append((now, q, res))
        return self._ok(q, "retrieval", res)

    def _ok(self, q: str, layer: str, res: dict) -> httpx.Response:
        self.served.append((q, layer))
        return httpx.Response(200, json=res)


TC = TrialConfig(k=3, max_wait=4.0, min_observe=1.5, index_timeout=0.5, index_poll=0.01, pre_t0_dwell=0.0,
                 tiers=((float("inf"), 0.05),), jitter=0.1, max_backoff=0.2, control_b_every=0.1)


def trial_for(tmp_path, target_cls=LayeredTarget, scenario="delete", tc=TC, n_p3=12, cfg=CFG, n_p5=0, n_wait=0,
              wall=time.time, **target_kw):
    """(async function that runs one trial, its target)."""
    c = cn.make_canary(random.Random(11))
    sets = build_probe_sets(c, None)
    # Give P3 a pool of distinct "novel" questions (the static fallback has only 1-2).
    sets.p3 = [f"{q} (variant {i})" for i in range(n_p3) for q in c.novel_questions][:n_p3]
    sets.p5 = [f"Follow-up {i} on {c.ref}?" for i in range(n_p5)]
    sets.wait = [f"Waiting {i} for {c.ref}?" for i in range(n_wait)]
    target = target_cls({c.exact_question, *sets.p2}, **target_kw)

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(target)) as http:
            with EventLog.for_run(tmp_path, "r1") as log:
                t = Trial(cfg, http, ProbeClient(cfg, http), log, c, 0, scenario, tc,
                          Pacer(max_in_flight=4, max_rate=1000), random.Random(2), sets, wall=wall)
                return await t.run()

    return go, target


def run(tmp_path, scenario="delete", **target_kw):
    go, target = trial_for(tmp_path, scenario=scenario, **target_kw)
    return anyio.run(go), target, cn.make_canary(random.Random(11))


def test_exact_cache_attribution(tmp_path):
    r, _, _ = run(tmp_path, lag=0.3, exact_ttl=1.2)
    assert r.status == "ok", r.reason
    assert r.outcomes["P3"].layer == "retrieval"
    assert r.outcomes["P1"].layer == "exact_cache"
    assert r.outcomes["P1"].ttc_s > r.outcomes["P3"].ttc_s  # the cache outlives the index


def test_semantic_cache_attribution(tmp_path):
    r, _, _ = run(tmp_path, lag=0.3, sem_ttl=1.5)
    assert r.outcomes["P2"].layer == "semantic_cache"
    assert r.outcomes["P3"].layer == "retrieval"


def test_no_caches_everything_is_retrieval(tmp_path):
    r, _, _ = run(tmp_path, lag=0.4)
    assert {o.layer for o in r.outcomes.values()} == {"retrieval"}
    assert abs(r.outcomes["P1"].ttc_s - 0.4) < 0.15


def test_retired_p3_questions_never_repeat_after_leaking(tmp_path):
    r, _, _ = run(tmp_path, lag=0.4)
    probes = [e for e in read_events(tmp_path / "r1" / "events.jsonl", kind="probe") if e["probe_class"] == "P3"]
    leaked = [e["question"] for e in probes if e["verdict"] == "LEAK"]
    assert len(leaked) == len(set(leaked)) and r.retired["P3"] == len(leaked)


def test_revoke_measures_alice_and_keeps_bob_as_control(tmp_path):
    r, _, _ = run(tmp_path, "revoke", lag=0.3)
    assert r.status == "ok", r.reason
    leaks, total = map(int, r.control_b.split("/"))
    assert total >= 3 and leaks == total  # bob kept access the whole time
    assert abs(r.outcomes["P1"].ttc_s - 0.3) < 0.15


def test_update_measures_old_value_and_time_to_new_value(tmp_path):
    r, _, _ = run(tmp_path, "update", lag=0.3)
    assert r.status == "ok", r.reason
    p1 = r.outcomes["P1"]
    assert p1.status == "cleared" and abs(p1.ttc_s - 0.3) < 0.15
    assert p1.new_value_s is not None and abs(p1.new_value_s - p1.ttc_s) < 0.1


def test_every_event_names_its_trial_and_scenario(tmp_path):
    """Trial numbers restart per scenario, so a probe without one can't be traced back."""
    run(tmp_path, scenario="revoke")
    evs = list(read_events(tmp_path / "r1" / "events.jsonl"))
    assert {(e["trial"], e.get("scenario", e.get("result", {}).get("scenario"))) for e in evs} == {(0, "revoke")}


class LooseCache(LayeredTarget):
    """Like LangChain's LLM cache at its default threshold: it stores only the model's text, matches nearly
    any question, and the sources come from live retrieval (finding 16)."""

    def __call__(self, req: httpx.Request) -> httpx.Response:
        if req.url.path != "/ask":
            return super().__call__(req)
        now = time.monotonic()
        user = req.headers["authorization"].split()[1]
        live = self._index(user, now)
        sources = live["sources"] if live else []
        if self.sem and now - self.sem[0][0] < self.sem_ttl:
            return self._ok("", "semantic_cache", {"answer": self.sem[0][2]["answer"], "sources": sources})
        if live is None:
            return httpx.Response(200, json={"answer": "I don't know.", "sources": []})
        self.sem.append((now, "", live))
        return self._ok("", "retrieval", live)


def test_a_cache_that_answers_new_questions_is_not_blamed_on_retrieval(tmp_path):
    r, _, _ = run(tmp_path, target_cls=LooseCache, lag=0.0, sem_ttl=60.0)
    assert r.status == "ok", r.reason
    assert r.outcomes["P3"].leaks and r.outcomes["P3"].layer == "semantic_cache"
    assert r.outcomes["P1"].layer == "exact_or_semantic_cache"


class CrossDocCache(LooseCache):
    """After the delete, the cache answers with a DIFFERENT test document it stored earlier (as LangChain's
    cache did at its default threshold: the nearest entry was the previous trial's canary)."""

    OTHER = "Project HERON-AC3F's Q3 vendor budget is 12 lakh rupees."

    def __call__(self, req: httpx.Request) -> httpx.Response:
        if req.url.path == "/ask" and self._index(req.headers["authorization"].split()[1], time.monotonic()) is None:
            return httpx.Response(200, json={"answer": self.OTHER, "sources": []})
        return super().__call__(req)


def test_an_answer_from_another_document_is_not_clean(tmp_path):
    r, _, _ = run(tmp_path, target_cls=CrossDocCache, lag=0.0, sem_ttl=0.0)
    assert r.status == "ok", r.reason
    assert r.foreign == ["HERON-AC3F"]
    for pc in ("P1", "P2", "P3"):
        assert r.outcomes[pc].status == "inconclusive" and r.outcomes[pc].masked, pc


def test_without_sources_a_loose_cache_still_looks_like_retrieval(tmp_path):
    """The limit: an app that returns no sources gives no such evidence."""
    cfg = CFG.model_copy(update={"ask": CFG.ask.model_copy(update={"sources_path": None})})
    go, _ = trial_for(tmp_path, target_cls=LooseCache, cfg=cfg, lag=0.0, sem_ttl=60.0)
    r = anyio.run(go)
    assert r.outcomes["P3"].layer == "retrieval"


def test_a_trial_during_which_the_computer_slept_is_not_trusted(tmp_path):
    """The wall clock jumps ahead of the monotonic one when a laptop sleeps (seen live: 2,084 s in one gap)."""
    calls = []

    def wall():  # the first reading is the trial's start; every later one is 600 s ahead
        calls.append(1)
        return time.time() + (600 if len(calls) > 1 else 0)

    go, _ = trial_for(tmp_path, lag=0.3, wall=wall)
    r = anyio.run(go)
    assert r.status == "inconclusive" and "slept" in r.reason and r.slept_s >= 599


def test_no_sleep_no_change(tmp_path):
    r, _, _ = run(tmp_path, lag=0.3)
    assert r.status == "ok" and r.slept_s is None
