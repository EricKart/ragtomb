"""Leaky demo RAG app.

Ask path, in order:
  1. exact answer cache            -> X-Served-By: exact_cache
  2. semantic cache                -> semantic_cache
  3. retrieval vs session memory   -> retrieval:primary | retrieval:replica | memory
Answer generation is an extractive stub: the answer is the top retrieved chunk, no LLM.

Auth for the demo: `Authorization: Bearer <user>`; the token *is* the user name (alice, bob, ...).
"""

from __future__ import annotations

import random
import uuid
from contextlib import asynccontextmanager
from typing import Any

import redis
from fastapi import FastAPI, Header, HTTPException, Response
from pydantic import BaseModel

from . import embed as emb
from .cache import Caches
from .config import settings
from .memory import Memory
from .seed import SEED_ACL, SEED_DOCS
from .store import Store

S = settings()
R = redis.Redis.from_url(S.redis_url, decode_responses=True)
store = Store(S)
caches = Caches(S, R)
memory = Memory(S, R, store)

SYNC_QUEUE = "sync:queue"
IDK = "I don't know."


@asynccontextmanager
async def lifespan(_: FastAPI):
    emb.embed_one("warm up")  # load the model before the first request
    if S.seed_corpus and store.doc_count() == 0:
        for doc_id, text in SEED_DOCS.items():
            store.create_doc(doc_id, text, SEED_ACL)
        R.rpush(SYNC_QUEUE, "*")
    yield


app = FastAPI(title="ragtomb leaky demo", lifespan=lifespan)


# ---------- models ----------


class DocIn(BaseModel):
    text: str
    acl: list[str] = []
    doc_id: str | None = None


class DocUpdate(BaseModel):
    text: str


class AclChange(BaseModel):
    user: str


class AskIn(BaseModel):
    question: str
    session_id: str | None = None


# ---------- helpers ----------


def _user(authorization: str | None) -> str:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(401, "missing bearer token")
    user = authorization.split(" ", 1)[1].strip()
    if not user:
        raise HTTPException(401, "empty bearer token")
    return user


def _changed(doc_id: str) -> None:
    caches.on_change(doc_id)
    if S.sync_mode == "event":
        R.rpush(SYNC_QUEUE, doc_id)


def _generate(user: str, qvec: list[float], session_id: str | None) -> tuple[dict[str, Any], str]:
    use_replica = random.random() < S.read_from_replica
    layer = "retrieval:replica" if use_replica else "retrieval:primary"
    hits = [
        h
        for h in store.search(qvec, user, S.top_k, replica=use_replica, acl_check=S.acl_check)
        if h["score"] >= S.min_score
    ]

    mem = memory.best(session_id, qvec, user) if session_id else None
    if mem and mem[0] >= S.memory_min_score and (not hits or mem[0] > hits[0]["score"]):
        return mem[1], "memory"

    if not hits:
        return {"answer": IDK, "sources": []}, layer
    sources = [
        {"doc_id": h["doc_id"], "doc_version": h["doc_version"], "chunk_id": h["chunk_id"], "score": round(h["score"], 4)}
        for h in hits
    ]
    return {"answer": hits[0]["text"], "sources": sources}, layer


# ---------- endpoints ----------


@app.get("/healthz")
def healthz() -> dict[str, Any]:
    return {
        "ok": True,
        "profile": {
            "cache_enabled": S.cache_enabled,
            "semantic_cache_threshold": S.semantic_cache_threshold,
            "cache_ttl": S.cache_ttl,
            "cache_invalidate": S.cache_invalidate,
            "cache_key_includes_acl": S.cache_key_includes_acl,
            "cache_misses": S.cache_misses,
            "sync_mode": S.sync_mode,
            "sync_interval": S.sync_interval,
            "read_from_replica": S.read_from_replica,
            "acl_check": S.acl_check,
            "memory_recheck": S.memory_recheck,
            "test_mode": S.test_mode,
        },
    }


@app.post("/docs", status_code=201)
def create_doc(body: DocIn) -> dict[str, Any]:
    doc_id = body.doc_id or f"doc_{uuid.uuid4().hex[:12]}"
    if store.get_doc(doc_id):
        raise HTTPException(409, "doc_id exists")
    row = store.create_doc(doc_id, body.text, body.acl)
    _changed(doc_id)
    return row


@app.get("/docs/{doc_id}")
def get_doc(doc_id: str) -> dict[str, Any]:
    row = store.get_doc(doc_id)
    if not row:
        raise HTTPException(404, "not found")
    return row


@app.put("/docs/{doc_id}")
def update_doc(doc_id: str, body: DocUpdate) -> dict[str, Any]:
    row = store.update_doc(doc_id, body.text)
    if not row:
        raise HTTPException(404, "not found")
    _changed(doc_id)
    return row


@app.delete("/docs/{doc_id}")
def delete_doc(doc_id: str) -> dict[str, Any]:
    if not store.delete_doc(doc_id):
        raise HTTPException(404, "not found")
    _changed(doc_id)
    return {"deleted": doc_id}


@app.post("/docs/{doc_id}/acl/remove")
def acl_remove(doc_id: str, body: AclChange) -> dict[str, Any]:
    row = store.acl_remove(doc_id, body.user)
    if not row:
        raise HTTPException(404, "not found")
    _changed(doc_id)
    return row


@app.post("/docs/{doc_id}/acl/add")
def acl_add(doc_id: str, body: AclChange) -> dict[str, Any]:
    row = store.acl_add(doc_id, body.user)
    if not row:
        raise HTTPException(404, "not found")
    _changed(doc_id)
    return row


@app.post("/admin/sync", status_code=202)
def trigger_sync() -> dict[str, Any]:
    """Run the sync job now, in either mode (for the v1.1 re-sync scenario)."""
    R.rpush(SYNC_QUEUE, "*")
    return {"queued": True}


@app.post("/ask")
def ask(body: AskIn, response: Response, authorization: str | None = Header(None)) -> dict[str, Any]:
    user = _user(authorization)
    q = body.question.strip()
    if not q:
        raise HTTPException(422, "empty question")
    scope = caches.scope(user)
    qvec = emb.embed_one(q)

    result: dict[str, Any] | None = None
    if S.cache_enabled:
        result, layer = caches.get_exact(scope, q), "exact_cache"
        if result is None:
            result, layer = caches.get_semantic(scope, qvec), "semantic_cache"
    if result is None:
        result, layer = _generate(user, qvec, body.session_id)
        # "I don't know" is cached only with CACHE_MISSES=1: a new document then stays invisible for CACHE_TTL.
        if S.cache_enabled and (result["sources"] or S.cache_misses) and layer != "memory":
            caches.put(scope, q, qvec, result)

    if body.session_id and result["sources"]:
        memory.append(body.session_id, q, qvec, result)
    if S.test_mode:
        response.headers["X-Served-By"] = layer
    return {"answer": result["answer"], "sources": result["sources"], "session_id": body.session_id}
