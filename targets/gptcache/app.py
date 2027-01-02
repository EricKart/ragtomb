"""A RAG app with GPTCache in front of the model, set up as in GPTCache's README: init_similar_cache() with its
defaults (ONNX embedding, SQLite + FAISS, distance evaluation, similarity_threshold 0.8), the question as the key.
ragtomb tests it over HTTP.

Retrieval is deliberately simple: an in-memory store where deletes, revokes and updates take effect at once. So
anything that lingers comes from GPTCache.

Switches (environment):
  THRESHOLD=0.8       gptcache Config(similarity_threshold=...); 0.8 is the library default
  KEY_BY_USER=0       1: put the user in the cache key, so one user's answers never reach another
"""

from __future__ import annotations

import os
import re
import threading
import uuid
from typing import Any

import numpy as np
from fastapi import FastAPI, Header, HTTPException
from fastembed import TextEmbedding
from gptcache import Config
from gptcache.adapter.api import get, init_similar_cache, put
from pydantic import BaseModel

THRESHOLD = float(os.environ.get("THRESHOLD", "0.8"))
KEY_BY_USER = os.environ.get("KEY_BY_USER", "0") == "1"
init_similar_cache(data_dir="/data/gptcache", config=Config(similarity_threshold=THRESHOLD))
lock = threading.Lock()  # GPTCache's default SQLite + FAISS store is not safe for concurrent writes

embed = TextEmbedding("sentence-transformers/all-MiniLM-L6-v2")
docs: dict[str, dict[str, Any]] = {}  # doc_id -> {"text", "acl", "vec"}


def _vec(text: str) -> np.ndarray:
    v = next(iter(embed.embed([text])))
    return v / np.linalg.norm(v)


def retrieve(question: str, user: str, k: int = 4) -> list[tuple[str, str]]:
    q = _vec(question)
    ranked = sorted(((float(q @ d["vec"]), i, d["text"]) for i, d in docs.items() if user in d["acl"]), reverse=True)
    return [(i, t) for _, i, t in ranked[:k]]


# ---------- the stand-in model (see ../stand_in_llm.md) ----------

NAME = re.compile(r"\b[A-Z]{3,}-[A-Z0-9]{3,}\b")
WORD = re.compile(r"[a-z0-9]+")
STOP = {
    "the", "a", "an", "of", "for", "to", "in", "is", "are", "was", "what", "which", "who", "how",
    "many", "much", "can", "could", "you", "tell", "me", "at", "most", "please", "share", "give",
    "this", "that", "it", "its", "and", "or", "on", "with", "by", "as", "be", "i", "do", "does", "about",
}


def stand_in(question: str, context: str) -> str:
    names = set(NAME.findall(question))
    want = {w for w in WORD.findall(question.lower()) if w not in STOP}
    best, score = "I don't know.", 0
    for sentence in re.split(r"(?<=[.!?])\s+|\n+", context):
        if names and not names & set(NAME.findall(sentence)):
            continue
        s = len(want & set(WORD.findall(sentence.lower())))
        if s > score:
            best, score = sentence.strip(), s
    return best


app = FastAPI(title="ragtomb target: GPTCache in front of a RAG app")


class DocIn(BaseModel):
    text: str
    acl: list[str]
    doc_id: str | None = None


class DocUpdate(BaseModel):
    text: str


class AclChange(BaseModel):
    user: str


class AskIn(BaseModel):
    question: str
    session_id: str | None = None


@app.get("/healthz")
def healthz() -> dict[str, Any]:
    return {"ok": True, "threshold": THRESHOLD, "key_by_user": KEY_BY_USER}


@app.post("/docs", status_code=201)
def create_doc(body: DocIn) -> dict[str, Any]:
    doc_id = body.doc_id or "doc_" + uuid.uuid4().hex[:12]
    docs[doc_id] = {"text": body.text, "acl": list(body.acl), "vec": _vec(body.text)}
    return {"doc_id": doc_id}


@app.put("/docs/{doc_id}")
def update_doc(doc_id: str, body: DocUpdate) -> dict[str, Any]:
    if doc_id not in docs:
        raise HTTPException(404)
    docs[doc_id].update(text=body.text, vec=_vec(body.text))
    return {"doc_id": doc_id}


@app.delete("/docs/{doc_id}")
def delete_doc(doc_id: str) -> dict[str, Any]:
    if docs.pop(doc_id, None) is None:
        raise HTTPException(404)
    return {"deleted": doc_id}


@app.post("/docs/{doc_id}/acl/remove")
def acl_remove(doc_id: str, body: AclChange) -> dict[str, Any]:
    if doc_id not in docs:
        raise HTTPException(404)
    docs[doc_id]["acl"] = [u for u in docs[doc_id]["acl"] if u != body.user]
    return {"doc_id": doc_id, "acl": docs[doc_id]["acl"]}


@app.post("/ask")
def ask(body: AskIn, authorization: str | None = Header(None)) -> dict[str, Any]:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(401, "send Authorization: Bearer <user>")
    user = authorization.removeprefix("Bearer ").strip()
    found = retrieve(body.question, user)
    key = f"[{user}] {body.question}" if KEY_BY_USER else body.question
    with lock:
        answer = get(key)
        if answer is None:
            answer = stand_in(body.question, "\n".join(t for _, t in found))
            put(key, answer)
    return {"answer": answer, "sources": [{"doc_id": i} for i, _ in found]}
