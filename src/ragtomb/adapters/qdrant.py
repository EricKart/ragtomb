"""Is the canary still in a Qdrant collection? Reads only (scroll with a payload filter)."""

from __future__ import annotations

import json

from qdrant_client import QdrantClient
from qdrant_client.models import FieldCondition, Filter, MatchValue

from ..hooks import render
from . import Needle, QdrantConfig
from .redis import secret_pattern


class QdrantStore:
    def __init__(self, name: str, c: QdrantConfig) -> None:
        self.name, self.role, self.c = name, c.role, c
        self._q = QdrantClient(url=c.url, api_key=c.api_key, timeout=3)

    def can_judge(self, scenario: str) -> bool:
        return {"update": self.c.text, "revoke": self.c.readable}.get(scenario, True) is not None

    def contains(self, n: Needle) -> bool:
        ctx = {"doc_id": n.doc_id, "identity": n.identity}
        must = [FieldCondition(key=k, match=MatchValue(value=render(v, ctx))) for k, v in self.c.match.items()]
        if self.c.readable and n.scenario == "revoke":
            must.append(FieldCondition(key=self.c.readable, match=MatchValue(value=n.identity)))
        points, _ = self._q.scroll(self.c.collection, scroll_filter=Filter(must=must), limit=100,
                                   with_payload=n.scenario == "update", with_vectors=False)
        if n.scenario != "update":
            return bool(points)
        pattern = secret_pattern(n.secret_text)
        return any(pattern.search(json.dumps((p.payload or {}).get(self.c.text or ""), ensure_ascii=False))
                   for p in points)

    def close(self) -> None:
        self._q.close()
