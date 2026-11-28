"""Per-session conversation memory in Redis (mem:<session_id>).

Each turn stores the question embedding and the answer with its sources. A later question in the
same session can be answered from a past turn if it is similar enough to the earlier question.
With MEMORY_RECHECK=0 (leaky) that happens even after the cited doc is deleted or revoked.
"""

from __future__ import annotations

import json
from typing import Any

import redis

from . import embed as emb
from .config import Settings
from .store import Store

MAX_TURNS = 20
SESSION_TTL = 3600


class Memory:
    def __init__(self, s: Settings, r: redis.Redis, store: Store) -> None:
        self.s = s
        self.r = r
        self.store = store

    def append(self, session_id: str, question: str, qvec: list[float], result: dict[str, Any]) -> None:
        key = f"mem:{session_id}"
        p = self.r.pipeline()
        p.rpush(key, json.dumps({"q": question, "vec": qvec, "result": result}))
        p.ltrim(key, -MAX_TURNS, -1)
        p.expire(key, SESSION_TTL)
        p.execute()

    def best(self, session_id: str, qvec: list[float], user: str) -> tuple[float, dict[str, Any]] | None:
        best: tuple[float, dict[str, Any]] | None = None
        for raw in self.r.lrange(f"mem:{session_id}", 0, -1):
            e = json.loads(raw)
            if self.s.memory_recheck and not all(
                self.store.readable(src["doc_id"], src["doc_version"], user)
                for src in e["result"]["sources"]
            ):
                continue
            sc = emb.cosine(qvec, e["vec"])
            if best is None or sc > best[0]:
                best = (sc, e["result"])
        return best
