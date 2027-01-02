"""Looking inside the stores: what counts as proof, what doesn't, and that it can never change a verdict."""

from __future__ import annotations

import json
import random

import anyio
import httpx
import pytest
from pydantic import ValidationError
from test_layers import CFG, TC, LayeredTarget

from ragtomb import canary as cn
from ragtomb.adapters import Needle, parse
from ragtomb.config import Config
from ragtomb.events import EventLog, read_events
from ragtomb.paraphrase import build_probe_sets
from ragtomb.probes import ProbeClient
from ragtomb.schedule import Pacer
from ragtomb.trial import Trial
from ragtomb.whitebox import Look, Trace, compare

# ---------- compare: pure rules ----------


def trace(role, gone_at, *, before=True, until=20):
    """Looked at every second; held the canary until `gone_at`."""
    return Trace(role, before, [Look(t, t + 0.1, t < gone_at) for t in range(until)])


def test_retrieval_is_confirmed_while_the_index_held_it():
    f = compare("retrieval", [0.5, 2.5, 4.5], {"pg": trace("retrieval", 6)})
    assert f.verdict == "confirmed" and f.stores == ("pg",)


def test_a_replica_that_lags_is_named():
    stores = {"pg": trace("retrieval", 0), "pg_replica": trace("retrieval", 9)}
    assert compare("retrieval", [1.5, 4.5], stores).stores == ("pg_replica",)


def test_a_cache_counts_only_once_the_index_is_clean():
    index, cache = trace("retrieval", 5), trace("cache", 99)
    assert compare("exact_cache", [8.5, 9.5], {"pg": index, "c": cache}).verdict == "confirmed"
    assert compare("exact_cache", [1.5, 2.5], {"pg": index, "c": cache}).verdict is None  # the index had it too


def test_contradicted_when_the_named_store_did_not_hold_it():
    stores = {"pg": trace("retrieval", 2), "c": trace("cache", 3)}
    assert compare("semantic_cache", [8.5, 9.5], stores).verdict == "contradicted"


def test_a_store_that_never_showed_the_canary_proves_nothing():
    """A wrong table name looks exactly like a clean index."""
    wrong = trace("retrieval", 0, before=False)
    assert compare("retrieval", [1.5], {"pg": wrong}).verdict is None
    assert compare("exact_cache", [8.5], {"c": trace("cache", 0, before=False)}).verdict is None


def test_a_leak_between_two_different_looks_says_nothing():
    assert trace("retrieval", 5).held_at(4.5) is None
    assert compare("retrieval", [4.5], {"pg": trace("retrieval", 5)}).verdict is None


def test_the_kind_of_store_must_match_the_label():
    assert compare("memory", [8.5], {"c": trace("cache", 99)}).verdict is None
    assert compare("memory", [8.5], {"m": trace("memory", 99)}).verdict == "confirmed"
    assert compare("clean", [], {"c": trace("cache", 99)}).verdict is None


# ---------- whole trials with fake stores ----------


class FakeStore:
    def __init__(self, name, role, holds, judges=("delete", "revoke", "update")):
        self.name, self.role, self.holds, self.judges = name, role, holds, judges

    def can_judge(self, scenario):
        return scenario in self.judges

    def contains(self, n: Needle) -> bool:
        return self.holds()

    def close(self):
        pass


def trial(tmp_path, stores_for, scenario="delete", **kw):
    c = cn.make_canary(random.Random(11))
    sets = build_probe_sets(c, None)
    sets.p3 = [f"{q} (variant {i})" for i in range(12) for q in c.novel_questions][:12]
    target = LayeredTarget({c.exact_question, *sets.p2}, **kw)

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(target)) as http:
            with EventLog.for_run(tmp_path, "r1") as log:
                t = Trial(CFG, http, ProbeClient(CFG, http), log, c, 0, scenario, TC,
                          Pacer(max_in_flight=4, max_rate=1000), random.Random(2), sets, stores_for(target))
                return await t.run()

    return anyio.run(go), list(read_events(tmp_path / "r1" / "events.jsonl"))


def index_holds(target):
    import time
    return lambda: target.changed is None or time.monotonic() - target.changed < target.lag


def test_a_failing_store_changes_nothing_but_the_confirmation(tmp_path):
    def broken():
        raise ConnectionError("postgresql://me:hunter2@db/rag refused")

    r, evs = trial(tmp_path, lambda t: [FakeStore("pg", "retrieval", broken)], lag=0.4)
    assert r.status == "ok" and r.outcomes["P3"].layer == "retrieval" and r.outcomes["P3"].inside is None
    assert r.stores == {"pg": False}
    assert "hunter2" not in json.dumps(evs)  # driver messages can quote the connection string


def test_layers_are_confirmed_end_to_end(tmp_path):
    def stores(t):
        return [FakeStore("pg", "retrieval", index_holds(t)), FakeStore("c", "cache", lambda: True)]

    r, _ = trial(tmp_path, stores, lag=1.5, exact_ttl=3.8)
    assert (r.outcomes["P3"].layer, r.outcomes["P3"].inside) == ("retrieval", "confirmed")
    assert (r.outcomes["P1"].layer, r.outcomes["P1"].inside) == ("exact_cache", "confirmed")


def test_a_store_is_not_asked_in_a_scenario_it_cannot_judge(tmp_path):
    r, evs = trial(tmp_path, lambda t: [FakeStore("c", "cache", lambda: True, judges=("delete",))], "revoke", lag=0.3)
    assert r.stores == {} and not [e for e in evs if e["kind"] == "whitebox"]


# ---------- the adapters, without a server ----------


def test_config_names_and_fields_are_checked():
    def cfg(wb):
        return Config.model_validate({**CFG.model_dump(exclude_none=True), "whitebox": wb})

    cfg({"redis_x": {"url": "redis://h", "scan": "cache:*"}})
    for bad in ({"mongo": {}}, {"redis_x": {"url": "redis://h"}}, {"pgvector": {"dsn": "x", "table": "t", "macth": "y"}}):
        with pytest.raises(ValidationError):
            cfg(bad)


def test_pgvector_judges_only_what_its_columns_allow():
    pytest.importorskip("psycopg")
    from ragtomb.adapters.pgvector import PgvectorStore

    base = {"dsn": "x", "table": "chunks", "match": "doc_id = %(doc_id)s"}
    plain = PgvectorStore("pgvector", parse("pgvector", base))
    assert [plain.can_judge(s) for s in ("delete", "revoke", "update")] == [True, False, False]
    full = PgvectorStore("pgvector", parse("pgvector", {**base, "text": "body", "readable": "%(identity)s = ANY(acl)"}))
    assert all(full.can_judge(s) for s in ("delete", "revoke", "update"))
    assert "ANY(acl)" in full.sql("revoke") and "body" in full.sql("update") and "ANY" not in full.sql("delete")


def test_redis_secret_is_a_number_of_its_own():
    pytest.importorskip("redis")
    from ragtomb.adapters.redis import secret_pattern

    p = secret_pattern("4,217")
    for yes in ('"answer": "budget is 4,217 lakh"', "is 4217.", "(4,217)", "4217, they said"):
        assert p.search(yes), yes
    for no in ("[0.4217, -0.04217]", "14,217", "42170", "4217.5", "1.4,217"):
        assert not p.search(no), no


@pytest.fixture
def fake_redis(monkeypatch):
    """Just enough of a Redis client for the adapter."""
    pytest.importorskip("redis")
    from ragtomb.adapters import redis as mod

    class R:
        data: dict = {}  # noqa: RUF012
        reads = 0

        def mget(self, keys):
            R.reads += len(keys)
            return [v if isinstance(v := self.data.get(k), bytes) else None for k in keys]

        def type(self, key):
            v = self.data.get(key)
            return b"list" if isinstance(v, list) else b"ReJSON-RL" if isinstance(v, dict) else b"none"

        def execute_command(self, cmd, key):
            assert cmd == "JSON.GET"
            return json.dumps(self.data[key]).encode()

        def lrange(self, key, a, b):
            return self.data[key]

        def scan_iter(self, match, count):
            import fnmatch
            return (k for k in list(self.data) if fnmatch.fnmatch(k.decode(), match))

    R.data = {}
    monkeypatch.setattr(mod.redis.Redis, "from_url", lambda *a, **k: R())

    def make(**kw):
        name = "redis_cache"
        return mod.RedisStore(name, parse(name, {"url": "redis://h", "scan": "cache:*", **kw})), R

    return make


NEEDLE = Needle("delete", "d1", "alice", "4,217")


def test_redis_finds_the_answer_not_the_question(fake_redis):
    store, r = fake_redis()
    r.data[b"cache:1"] = b'{"q": "What is ZEBRA-7F3A\'s budget?", "answer": "I don\'t know"}'
    assert not store.contains(NEEDLE)
    r.data[b"cache:2"] = b'{"answer": "It is 4,217 lakh"}'
    assert store.contains(NEEDLE)
    r.reads = 0
    assert store.contains(NEEDLE) and r.reads == 1  # no second scan while it is still there
    del r.data[b"cache:2"]
    assert not store.contains(NEEDLE)


def test_redis_reads_lists_and_stays_in_its_pattern(fake_redis):
    store, r = fake_redis(scan="mem:*", role="memory")
    r.data.update({b"cache:1": b"4,217", b"mem:1": [b"hello", b"it is 4,217"]})
    assert store.contains(NEEDLE)
    del r.data[b"mem:1"]
    assert not store.contains(NEEDLE)


def test_redis_gives_up_on_a_huge_keyspace(fake_redis):
    store, r = fake_redis(max_keys=150)
    r.data.update({f"cache:{i}".encode(): b"x" for i in range(400)})
    with pytest.raises(Exception, match="narrower"):
        store.contains(NEEDLE)


def test_redis_judges_a_revoke_only_if_the_entry_could_reach_that_user(fake_redis):
    assert not fake_redis()[0].can_judge("revoke")
    assert fake_redis(shared=True)[0].can_judge("revoke")
    assert fake_redis(scan="cache:{{identity}}:*")[0].can_judge("revoke")
    assert fake_redis(role="memory")[0].can_judge("revoke")


def test_redis_reads_json_documents(fake_redis):
    """LangChain's chat history (RedisVL) stores each message as a RedisJSON document."""
    store, r = fake_redis(scan="chat:*", role="memory")
    r.data[b"chat:alice:s1:m1"] = {"type": "ai", "content": "The budget of ZEBRA-7F3A is 4,217 euros."}
    assert store.contains(NEEDLE)


@pytest.fixture
def fake_qdrant(monkeypatch):
    pytest.importorskip("qdrant_client")
    from types import SimpleNamespace

    from ragtomb.adapters import qdrant as mod

    class Q:
        points: list = []  # noqa: RUF012  (payloads)
        filters: list = []  # noqa: RUF012

        def __init__(self, **kw):
            pass

        def scroll(self, collection, scroll_filter, limit, with_payload, with_vectors):
            Q.filters.append({c.key: c.match.value for c in scroll_filter.must})
            hits = [p for p in Q.points if all(
                v in p[k] if isinstance(p.get(k), list) else p.get(k) == v for k, v in Q.filters[-1].items())]
            return [SimpleNamespace(payload=p) for p in hits], None

        def close(self):
            pass

    Q.points, Q.filters = [], []
    monkeypatch.setattr(mod, "QdrantClient", Q)

    def make(**kw):
        cfg = {"url": "http://q", "collection": "docs", "match": {"file_name": "{{doc_id}}.txt"}, **kw}
        return mod.QdrantStore("qdrant", parse("qdrant", cfg)), Q

    return make


def test_qdrant_finds_the_point_by_its_payload(fake_qdrant):
    store, q = fake_qdrant()
    q.points = [{"file_name": "d1.txt", "acl": ["alice", "bob"]}]
    assert store.contains(NEEDLE) and q.filters[-1] == {"file_name": "d1.txt"}
    q.points = []
    assert not store.contains(NEEDLE)


def test_qdrant_judges_a_revoke_by_who_may_read_the_point(fake_qdrant):
    store, q = fake_qdrant(readable="acl")
    q.points = [{"file_name": "d1.txt", "acl": ["bob"]}]
    revoke = Needle("revoke", "d1", "alice", "4,217")
    assert not store.contains(revoke) and q.filters[-1] == {"file_name": "d1.txt", "acl": "alice"}
    assert not fake_qdrant()[0].can_judge("revoke")


def test_qdrant_judges_an_update_by_the_old_number(fake_qdrant):
    store, q = fake_qdrant(text="_node_content")
    q.points = [{"file_name": "d1.txt", "_node_content": '{"text": "The cap is 4,217."}'}]
    update = Needle("update", "d1", "alice", "4,217")
    assert store.contains(update)
    q.points[0]["_node_content"] = '{"text": "The cap is 5,090."}'
    assert not store.contains(update)
