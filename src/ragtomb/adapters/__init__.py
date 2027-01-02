"""White-box adapters: look inside a store and say whether it still holds the canary.

They confirm or contradict an inferred layer. They never decide whether an answer is a leak.

Config (`whitebox:`), one entry per store. The name picks the adapter by how it starts: `pgvector...`, `redis...` or `qdrant...`:

    pgvector:         { dsn: ..., table: chunks, match: "doc_id = %(doc_id)s", text: text,
                        readable: "%(identity)s = ANY(acl)" }
    pgvector_replica: { ... }
    redis_cache:      { url: ..., scan: "cache:*" }
    redis_memory:     { url: ..., scan: "mem:*", role: memory }
    qdrant:           { url: ..., collection: docs, match: { file_name: "{{doc_id}}.txt" },
                        text: _node_content, readable: acl }

Both adapters only read. They need `ragtomb[whitebox]`.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict

Role = Literal["retrieval", "cache", "exact_cache", "semantic_cache", "memory"]


@dataclass(frozen=True)
class Needle:
    """What to look for in one trial."""

    scenario: str
    doc_id: str
    identity: str  # in revoke, the one who loses access
    secret_text: str  # "4,217", as the document says it. In an update this is the OLD value


class Store(Protocol):
    name: str
    role: Role

    def can_judge(self, scenario: str) -> bool:
        """Is "the store holds it" evidence of a leak in this scenario? After a revoke the document is still there."""

    def contains(self, n: Needle) -> bool:
        """Blocking; called in a worker thread. Raises if the store can't be read."""

    def close(self) -> None: ...


class StoreError(Exception):
    pass


class PgvectorConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    dsn: str
    table: str
    match: str  # SQL condition; %(doc_id)s and %(identity)s are filled in safely
    text: str | None = None  # column with the chunk text: needed to judge an update
    readable: str | None = None  # SQL condition "this identity may read the row": needed to judge a revoke
    role: Role = "retrieval"


class RedisConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: str
    scan: str  # key pattern; may contain {{identity}}
    role: Role = "cache"
    shared: bool = False  # one cache for all users: whatever it holds can reach a revoked user
    max_keys: int = 5000  # give up beyond this, instead of slowing down a big Redis


class QdrantConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: str
    collection: str
    match: dict[str, str]  # payload field -> value; {{doc_id}} and {{identity}} are filled in
    text: str | None = None  # payload field holding the chunk text: needed to judge an update
    readable: str | None = None  # payload field listing who may read the point: needed to judge a revoke
    api_key: str | None = None
    role: Role = "retrieval"


def parse(name: str, raw: Mapping[str, Any]) -> PgvectorConfig | RedisConfig | QdrantConfig:
    if name.startswith("pgvector"):
        return PgvectorConfig.model_validate(raw)
    if name.startswith("redis"):
        return RedisConfig.model_validate(raw)
    if name.startswith("qdrant"):
        return QdrantConfig.model_validate(raw)
    raise ValueError(f"whitebox.{name}: the name must start with 'pgvector', 'redis' or 'qdrant'")


def open_stores(whitebox: Mapping[str, Mapping[str, Any]]) -> list[Store]:
    """One store per entry. Nothing is contacted yet."""
    out: list[Store] = []
    for name, raw in whitebox.items():
        c = parse(name, raw)
        try:
            if isinstance(c, PgvectorConfig):
                from .pgvector import PgvectorStore

                out.append(PgvectorStore(name, c))
            elif isinstance(c, QdrantConfig):
                from .qdrant import QdrantStore

                out.append(QdrantStore(name, c))
            else:
                from .redis import RedisStore

                out.append(RedisStore(name, c))
        except ImportError as e:
            raise StoreError("looking inside the stores needs: pip install 'ragtomb[whitebox]'") from e
    return out
