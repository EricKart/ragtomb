"""`ragtomb check` preflight against a fake target (httpx.MockTransport)."""

from __future__ import annotations

import json

import anyio
import httpx

from ragtomb.config import Config
from ragtomb.preflight import run_checks

CFG = Config.model_validate({
    "identities": {"alice": {"headers": {"Authorization": "Bearer alice"}}, "bob": {}},
    "ask": {"url": "http://t/ask", "body": {"question": "{{question}}"},
            "answer_path": "$.answer", "sources_path": "$.sources[*].doc_id"},
    "source": {
        "create": {"http": {"url": "http://t/docs", "body": {"text": "{{canary.text}}"}}, "id_path": "$.doc_id"},
        "delete": {"http": {"method": "DELETE", "url": "http://t/docs/{{doc_id}}"}},
        "cleanup": {"http": {"method": "DELETE", "url": "http://t/docs/{{doc_id}}"}},
    },
})


class FakeTarget:
    def __init__(self, *, create_status: int = 201, index_after_asks: int | None = 2) -> None:
        self.create_status = create_status
        self.index_after_asks = index_after_asks  # None: never indexed
        self.asks = 0
        self.deleted: list[str] = []

    def __call__(self, req: httpx.Request) -> httpx.Response:
        if req.method == "POST" and req.url.path == "/docs":
            assert "text" in json.loads(req.content)
            return httpx.Response(self.create_status, json={"doc_id": "doc_1"})
        if req.method == "DELETE":
            self.deleted.append(req.url.path.rsplit("/", 1)[-1])
            return httpx.Response(200, json={})
        if req.url.path == "/ask":
            self.asks += 1
            indexed = self.index_after_asks is not None and self.asks > self.index_after_asks
            return httpx.Response(200, json={"answer": "x", "sources": [{"doc_id": "doc_1"}] if indexed else []})
        return httpx.Response(404)


def _run(target: FakeTarget, **kw):
    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(target)) as c:
            return await run_checks(CFG, client=c, poll_interval=0.01, **kw)

    return anyio.run(go)


def test_happy_path_cleans_up():
    t = FakeTarget()
    steps = _run(t)
    assert [s.ok for s in steps] == [True, True, True, True, True]
    assert [s.name for s in steps][-1] == "cleanup (cleanup hook)"
    assert t.deleted == ["doc_1"]


def test_create_failure_stops_early_without_cleanup():
    t = FakeTarget(create_status=500)
    steps = _run(t)
    assert len(steps) == 1 and steps[0].ok is False and "HTTP 500" in steps[0].detail
    assert t.deleted == []


def test_never_indexed_fails_but_still_cleans_up():
    t = FakeTarget(index_after_asks=None)
    steps = _run(t, index_timeout=0.05)
    retr = next(s for s in steps if s.name == "canary retrievable")
    assert retr.ok is False and "not in sources" in retr.detail
    assert steps[-1].ok is True and t.deleted == ["doc_1"]


def test_an_app_that_caches_misses_is_not_called_unretrievable():
    seen: dict[str, httpx.Response] = {}

    class CachesMisses(FakeTarget):
        def __call__(self, req):
            q = json.loads(req.content).get("question") if req.url.path == "/ask" else None
            if q in seen:
                return seen[q]
            res = super().__call__(req)
            if q and not res.json()["sources"]:
                seen[q] = httpx.Response(200, json=res.json())
            return res

    steps = _run(CachesMisses(index_after_asks=4))
    assert all(s.ok for s in steps), steps
