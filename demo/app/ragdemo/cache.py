"""Exact answer cache and semantic cache in Redis.

Key layout (whitebox `scan: "cache:*"` sees only payloads):
  cache:exact:<scope>:<sha>   answer payload, TTL = CACHE_TTL
  cache:sem:<scope>:<id>      {q, vec, result}, TTL = CACHE_TTL
  semidx:<scope>              set of semantic entry keys for that scope
  bydoc:<doc_id>              set of cache keys whose answer cites doc_id (used for invalidation)
  corpus:version              bumped on every source change

<scope> is "global" in the leaky profile, so one user's cached answer is served to everyone.
With CACHE_KEY_INCLUDES_ACL=1 it is "<user>:v<corpus_version>", so any change orphans old entries.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from typing import Any

import redis

from . import embed as emb
from .config import Settings


class Caches:
    def __init__(self, s: Settings, r: redis.Redis) -> None:
        self.s = s
        self.r = r

    def scope(self, user: str) -> str:
        if self.s.cache_key_includes_acl:
            v = int(self.r.get("corpus:version") or 0)
            return f"{user}:v{v}"
        return "global"

    @staticmethod
    def _exact_key(scope: str, question: str) -> str:
        norm = " ".join(question.split())
        return f"cache:exact:{scope}:{hashlib.sha256(norm.encode()).hexdigest()[:32]}"

    def get_exact(self, scope: str, question: str) -> dict[str, Any] | None:
        v = self.r.get(self._exact_key(scope, question))
        return json.loads(v) if v else None

    def get_semantic(self, scope: str, qvec: list[float]) -> dict[str, Any] | None:
        idx = f"semidx:{scope}"
        keys = list(self.r.smembers(idx))
        if not keys:
            return None
        best, best_score, dead = None, -1.0, []
        for k, v in zip(keys, self.r.mget(keys)):
            if v is None:  # expired
                dead.append(k)
                continue
            e = json.loads(v)
            sc = emb.cosine(qvec, e["vec"])
            if sc > best_score:
                best, best_score = e, sc
        if dead:
            self.r.srem(idx, *dead)
        if best is not None and best_score >= self.s.semantic_cache_threshold:
            return best["result"]
        return None

    def put(self, scope: str, question: str, qvec: list[float], result: dict[str, Any]) -> None:
        ttl = self.s.cache_ttl
        ek = self._exact_key(scope, question)
        sk = f"cache:sem:{scope}:{uuid.uuid4().hex}"
        p = self.r.pipeline()
        p.set(ek, json.dumps(result), ex=ttl)
        p.set(sk, json.dumps({"q": question, "vec": qvec, "result": result}), ex=ttl)
        p.sadd(f"semidx:{scope}", sk)
        for doc_id in {src["doc_id"] for src in result["sources"]}:
            p.sadd(f"bydoc:{doc_id}", ek, sk)
        p.execute()

    def on_change(self, doc_id: str) -> None:
        """Called after any create/update/delete/ACL change to a source document."""
        self.r.incr("corpus:version")
        if self.s.cache_invalidate:
            keys = list(self.r.smembers(f"bydoc:{doc_id}"))
            if keys:
                self.r.delete(*keys)
            self.r.delete(f"bydoc:{doc_id}")
