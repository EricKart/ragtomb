"""Fault switches for the leaky demo stack. Every switch is an environment variable.

See docs/DESIGN.md, "Leaky demo stack", for the leaky vs correct setting of each one.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from functools import lru_cache


def _bool(name: str, default: str) -> bool:
    return os.environ.get(name, default).strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    pg_primary_dsn: str
    pg_replica_dsn: str
    redis_url: str

    # Caches
    cache_enabled: bool  # 0 turns both answer caches off (the sync-only timing profile)
    semantic_cache_threshold: float  # cosine similarity needed for a semantic-cache hit
    cache_ttl: int  # seconds, applies to exact and semantic cache entries
    cache_invalidate: bool  # drop cache entries that cite a doc when it changes
    cache_key_includes_acl: bool  # scope cache keys by user + corpus version
    cache_misses: bool  # also cache "I don't know" (a common mistake; off in every profile)

    # Indexing
    sync_mode: str  # "periodic" or "event"
    sync_interval: float  # seconds between periodic syncs

    # Retrieval
    read_from_replica: float  # probability a query reads from the replica (0, 1, or in between)
    acl_check: str  # "index": trust chunks.acl (copied at sync); "query": join live documents
    top_k: int
    min_score: float  # below this, the extractive stub answers "I don't know."

    # Conversation memory
    memory_recheck: bool  # re-check memory turns against the live documents and ACLs
    memory_min_score: float

    test_mode: bool  # adds the X-Served-By ground-truth header
    seed_corpus: bool

    @classmethod
    def from_env(cls) -> Settings:
        e = os.environ.get
        s = cls(
            pg_primary_dsn=e("PG_PRIMARY_DSN", "postgresql://postgres:postgres@localhost:5432/rag"),
            pg_replica_dsn=e("PG_REPLICA_DSN", "postgresql://postgres:postgres@localhost:5433/rag"),
            redis_url=e("REDIS_URL", "redis://localhost:6379/0"),
            cache_enabled=_bool("CACHE_ENABLED", "1"),
            semantic_cache_threshold=float(e("SEMANTIC_CACHE_THRESHOLD", "0.88")),
            cache_ttl=int(e("CACHE_TTL", "600")),
            cache_invalidate=_bool("CACHE_INVALIDATE", "0"),
            cache_key_includes_acl=_bool("CACHE_KEY_INCLUDES_ACL", "0"),
            cache_misses=_bool("CACHE_MISSES", "0"),
            sync_mode=e("SYNC_MODE", "periodic"),
            sync_interval=float(e("SYNC_INTERVAL", "20")),
            read_from_replica=float(e("READ_FROM_REPLICA", "1")),
            acl_check=e("ACL_CHECK", "index"),
            top_k=int(e("TOP_K", "3")),
            min_score=float(e("MIN_SCORE", "0.5")),  # measured: off-topic seed docs <= 0.38, canary queries >= 0.65
            memory_recheck=_bool("MEMORY_RECHECK", "0"),
            memory_min_score=float(e("MEMORY_MIN_SCORE", "0.5")),
            test_mode=_bool("TEST_MODE", "1"),
            seed_corpus=_bool("SEED_CORPUS", "1"),
        )
        if s.sync_mode not in {"periodic", "event"}:
            raise ValueError(f"SYNC_MODE must be periodic or event, got {s.sync_mode!r}")
        if s.acl_check not in {"index", "query"}:
            raise ValueError(f"ACL_CHECK must be index or query, got {s.acl_check!r}")
        if not 0.0 <= s.read_from_replica <= 1.0:
            raise ValueError("READ_FROM_REPLICA must be between 0 and 1")
        return s


@lru_cache(maxsize=1)
def settings() -> Settings:
    return Settings.from_env()
