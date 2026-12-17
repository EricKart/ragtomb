"""P5: a leak that only a chat can explain. Plus P4, leaks visible only in the cited sources."""

from __future__ import annotations

import json

import anyio
import httpx
import pytest
from test_layers import CFG, TC, LayeredTarget, trial_for

from ragtomb.config import Config
from ragtomb.events import read_events

CHAT = Config.model_validate(CFG.model_dump() | {
    "ask": CFG.ask.model_dump() | {"body": {"question": "{{question}}", "session_id": "{{session_id}}"}}})


class ChatTarget(LayeredTarget):
    """LayeredTarget plus memory: a chat keeps its answers and reuses one when retrieval finds nothing."""

    def __init__(self, family, *, remembers=True, purge=False, **kw) -> None:
        super().__init__(family, **kw)
        self.remembers, self.purge, self.chats = remembers, purge, {}

    def __call__(self, req: httpx.Request) -> httpx.Response:
        res = super().__call__(req)
        if req.method == "DELETE" and self.purge:
            self.chats.clear()  # the app forgets at t0, but its index is still stale
        chat = json.loads(req.content).get("session_id") if req.url.path == "/ask" else None
        if chat is None or not self.remembers:
            return res
        if res.json()["sources"]:
            self.chats[chat] = res.json()
        elif chat in self.chats:
            self.served.append((self.last_q, "memory"))
            return httpx.Response(200, json=self.chats[chat])
        return res


def go(tmp_path, cfg=CHAT, cls=ChatTarget, scenario="delete", n_p5=10, **kw):
    trial, target = trial_for(tmp_path, cls, scenario, cfg=cfg, n_p5=n_p5, **kw)
    r = anyio.run(trial)
    probes = [e for e in read_events(tmp_path / "r1" / "events.jsonl") if e["kind"] == "probe"]
    return r, target, probes


def test_memory_that_never_forgets(tmp_path):
    r, target, _ = go(tmp_path, lag=0.3)
    assert r.outcomes["P5"].status == "never_cleared" and r.outcomes["P5"].layer == "memory"
    assert r.outcomes["P3"].status == "cleared" and r.outcomes["P3"].layer == "retrieval"
    assert "memory" in {layer for _, layer in target.served}


def test_update_finds_the_old_value_in_memory(tmp_path):
    """The index answers with the new value, so a memory that prefers its own copy is the only leak."""

    class OwnCopyFirst(ChatTarget):
        def __call__(self, req):
            chat = json.loads(req.content).get("session_id") if req.url.path == "/ask" else None
            return httpx.Response(200, json=self.chats[chat]) if chat in self.chats else super().__call__(req)

    r, _, _ = go(tmp_path, cls=OwnCopyFirst, scenario="update", lag=0.0)
    assert r.outcomes["P5"].layer == "memory" and r.outcomes["P3"].layer == "clean"


def test_stale_index_is_not_blamed_on_memory(tmp_path):
    r, _, _ = go(tmp_path, remembers=False, lag=0.5)
    assert r.outcomes["P5"].status == "cleared" and r.outcomes["P5"].layer == "retrieval"


def test_chat_refilled_by_our_own_probe_is_retired(tmp_path):
    """The app purges chats at t0, then a stale index answers a probe and that refills the chat.
    Asking in that chat again would blame memory for what the probe put there."""
    r, _, probes = go(tmp_path, purge=True, lag=0.5)
    assert r.outcomes["P5"].status == "cleared" and r.outcomes["P5"].layer == "retrieval"
    leaked = [e["session_id"] for e in probes
              if e["phase"] == "poll" and e["probe_class"] == "P5" and e["verdict"] == "LEAK"]
    assert leaked and len(leaked) == len(set(leaked))


def test_chats_open_with_the_exact_question_and_others_have_no_chat(tmp_path):
    r, _, probes = go(tmp_path)
    exact = probes[0]["question"]
    warm = [e for e in probes if e["phase"] == "warm" and e["probe_class"] == "P5"]
    assert len({e["session_id"] for e in warm}) == r.pools["P5"] == 10
    assert {e["question"] for e in warm} == {exact}
    p5 = [e for e in probes if e["phase"] == "poll" and e["probe_class"] == "P5"]
    assert exact not in {e["question"] for e in p5}
    assert all(e["session_id"] is None for e in probes if e["probe_class"] != "P5")


@pytest.mark.parametrize("cfg, n_p5", [(CFG, 10), (CHAT, 0)], ids=["config has no session_id", "no questions"])
def test_p5_is_left_out_when_it_cannot_run(tmp_path, cfg, n_p5):
    r, _, _ = go(tmp_path, cfg=cfg, n_p5=n_p5)
    assert r.status == "ok" and "P5" not in r.outcomes and "P5" not in r.pools


def test_chats_that_never_showed_the_canary_are_dropped(tmp_path):
    class NoAnswersInChats(ChatTarget):
        def __call__(self, req):
            if req.url.path == "/ask" and json.loads(req.content).get("session_id"):
                return httpx.Response(200, json={"answer": "I don't know.", "sources": []})
            return super().__call__(req)

    r, _, _ = go(tmp_path, cls=NoAnswersInChats)
    assert r.pools["P5"] == 0 and r.outcomes["P5"].status == "inconclusive"
    assert "before t0" in r.outcomes["P5"].reason


def test_source_only_leaks_are_counted(tmp_path):
    """P4: after the delete the app says "I don't know" but still cites the deleted document."""

    class CitesTheDeleted(LayeredTarget):
        def __call__(self, req):
            res = super().__call__(req)
            if self.change and req.url.path == "/ask":
                return httpx.Response(200, json={"answer": "I don't know.", "sources": [{"doc_id": "d1"}]})
            return res

    trial, _ = trial_for(tmp_path, CitesTheDeleted, tc=TC, lag=0.0)
    o = anyio.run(trial).outcomes["P1"]
    assert o.status == "never_cleared" and o.source_only == o.leaks > 0


def test_ordinary_leaks_are_not_source_only(tmp_path):
    r, _, _ = go(tmp_path, lag=0.5)
    assert r.outcomes["P1"].leaks and not any(o.source_only for o in r.outcomes.values())


def test_last_questions_wait_for_clean_retrieval(tmp_path):
    """Three questions would not outlast this stale index, and memory would never be tested."""
    r, _, _ = go(tmp_path, n_p5=3, lag=1.0)
    assert r.outcomes["P5"].status == "never_cleared" and r.outcomes["P5"].layer == "memory"


def test_reserve_is_released_when_p3_runs_out(tmp_path):
    r, _, _ = go(tmp_path, n_p5=3, n_p3=2, lag=3.0)  # retrieval's state stays unknown
    assert r.outcomes["P3"].status == r.outcomes["P5"].status == "inconclusive"
