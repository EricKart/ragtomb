"""A RAG app built the way the LangChain docs show it: pgvector for retrieval, a Redis semantic cache
in front of the model, and chat history in Redis. ragtomb tests it over HTTP.

Switches (environment):
  CACHE=semantic|none       the LLM cache, set with set_llm_cache() as in the docs (default: semantic)
  CACHE_DISTANCE=0.2        RedisSemanticCache's distance_threshold; 0.2 is the library default
  CACHE_TTL=                seconds; empty means entries never expire (the library default)
  CLEAR_CACHE_ON_WRITE=0    1: call cache.clear() after every change to a document
"""

from __future__ import annotations

import os
import re
import uuid
from typing import Any

from fastapi import FastAPI, Header, HTTPException
from fastembed import TextEmbedding
from langchain_core.chat_history import BaseChatMessageHistory
from langchain_core.documents import Document
from langchain_core.embeddings import Embeddings
from langchain_core.globals import set_llm_cache
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.output_parsers import StrOutputParser
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.prompts import ChatPromptTemplate, MessagesPlaceholder
from langchain_core.runnables.history import RunnableWithMessageHistory
from langchain_postgres import Column, PGEngine, PGVectorStore
from langchain_redis import RedisChatMessageHistory, RedisSemanticCache
from pydantic import BaseModel

PG = os.environ.get("PG_URL", "postgresql+psycopg://postgres:postgres@localhost:5432/rag")
REDIS = os.environ.get("REDIS_URL", "redis://localhost:6379")
TABLE = "chunks"



class MiniLM(Embeddings):
    """fastembed's all-MiniLM-L6-v2. (langchain-community 0.4.2's FastEmbedEmbeddings rejects fastembed 0.10:
    it compares version numbers as text, and "0.10.1" < "0.2.0".)"""

    def __init__(self) -> None:
        self.model = TextEmbedding("sentence-transformers/all-MiniLM-L6-v2")

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [v.tolist() for v in self.model.embed(texts)]

    def embed_query(self, text: str) -> list[float]:
        return self.embed_documents([text])[0]


embeddings = MiniLM()

engine = PGEngine.from_connection_string(url=PG)
try:
    engine.init_vectorstore_table(TABLE, vector_size=384,
                                  metadata_columns=[Column("doc_id", "TEXT"), Column("acl", "TEXT")])
except Exception as e:
    if "already exists" not in str(e):
        raise
store = PGVectorStore.create_sync(engine=engine, table_name=TABLE, embedding_service=embeddings,
                                  metadata_columns=["doc_id", "acl"], k=4)

cache: RedisSemanticCache | None = None
if os.environ.get("CACHE", "semantic") == "semantic":
    ttl = os.environ.get("CACHE_TTL") or None
    cache = RedisSemanticCache(embeddings=embeddings, redis_url=REDIS,
                               distance_threshold=float(os.environ.get("CACHE_DISTANCE", "0.2")),
                               ttl=int(ttl) if ttl else None)
    set_llm_cache(cache)
CLEAR_ON_WRITE = os.environ.get("CLEAR_CACHE_ON_WRITE", "0") == "1"


# ---------- the stand-in model (see ../stand_in_llm.md) ----------

NAME = re.compile(r"\b[A-Z]{3,}-[A-Z0-9]{3,}\b")
WORD = re.compile(r"[a-z0-9]+")
STOP = {
    "the", "a", "an", "of", "for", "to", "in", "is", "are", "was", "what", "which", "who", "how",
    "many", "much", "can", "could", "you", "tell", "me", "at", "most", "please", "share", "give",
    "this", "that", "it", "its", "and", "or", "on", "with", "by", "as", "be", "i", "do", "does", "about",
}


class StandInModel(BaseChatModel):
    """Repeats the sentence of the prompt that answers the question, or says it doesn't know."""

    @property
    def _llm_type(self) -> str:
        return "stand-in"

    def _generate(self, messages: list[BaseMessage], stop: Any = None, run_manager: Any = None,
                  **kw: Any) -> ChatResult:
        last = str(messages[-1].content)
        question = last.split("Question:", 1)[-1].split("Context:", 1)[0]
        text = "\n".join(str(m.content) for m in messages[:-1]) + "\n" + last.split("Context:", 1)[-1]
        names = set(NAME.findall(question))
        want = {w for w in WORD.findall(question.lower()) if w not in STOP}
        best, score = "I don't know.", 0
        for sentence in re.split(r"(?<=[.!?])\s+|\n+", text):
            if names and not names & set(NAME.findall(sentence)):
                continue
            s = len(want & set(WORD.findall(sentence.lower())))
            if s > score and "don't know" not in sentence:
                best, score = sentence.strip(), s
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content=best))])


# ---------- the chain, as in the LangChain RAG tutorial ----------

prompt = ChatPromptTemplate.from_messages([
    ("system", ("Answer the question using only the context and the conversation. "
               "If you don't know, say that you don't know.")),
    MessagesPlaceholder("history"),
    ("human", "Question: {question}\nContext: {context}"),
])
chain = prompt | StandInModel() | StrOutputParser()


def history(session_id: str) -> BaseChatMessageHistory:
    return RedisChatMessageHistory(session_id=session_id, redis_url=REDIS)


chat = RunnableWithMessageHistory(chain, history, input_messages_key="question", history_messages_key="history")

app = FastAPI(title="ragtomb target: LangChain + pgvector + Redis semantic cache")
docs: dict[str, dict[str, Any]] = {}  # doc_id -> {"text", "acl"}: the app's own record of its documents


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


def _write(doc_id: str) -> None:
    d = docs[doc_id]
    # One chunk per document: the test documents are a sentence or two. The id makes a re-add an upsert.
    store.add_documents([Document(d["text"], metadata={"doc_id": doc_id, "acl": "," + ",".join(d["acl"]) + ","})],
                        ids=[str(uuid.uuid5(uuid.NAMESPACE_URL, doc_id))])
    _changed()


def _changed() -> None:
    if cache is not None and CLEAR_ON_WRITE:
        cache.clear()


def _user(authorization: str | None) -> str:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(401, "send Authorization: Bearer <user>")
    return authorization.removeprefix("Bearer ").strip()


@app.get("/healthz")
def healthz() -> dict[str, Any]:
    return {"ok": True, "cache": os.environ.get("CACHE", "semantic"), "ttl": os.environ.get("CACHE_TTL") or None,
            "distance": os.environ.get("CACHE_DISTANCE", "0.2"), "clear_on_write": CLEAR_ON_WRITE}


@app.post("/docs", status_code=201)
def create_doc(body: DocIn) -> dict[str, Any]:
    doc_id = body.doc_id or "doc_" + uuid.uuid4().hex[:12]
    docs[doc_id] = {"text": body.text, "acl": list(body.acl)}
    _write(doc_id)
    return {"doc_id": doc_id}


@app.put("/docs/{doc_id}")
def update_doc(doc_id: str, body: DocUpdate) -> dict[str, Any]:
    if doc_id not in docs:
        raise HTTPException(404)
    docs[doc_id]["text"] = body.text
    _write(doc_id)
    return {"doc_id": doc_id}


@app.delete("/docs/{doc_id}")
def delete_doc(doc_id: str) -> dict[str, Any]:
    if docs.pop(doc_id, None) is None:
        raise HTTPException(404)
    store.delete(ids=[str(uuid.uuid5(uuid.NAMESPACE_URL, doc_id))])
    _changed()
    return {"deleted": doc_id}


@app.post("/docs/{doc_id}/acl/remove")
def acl_remove(doc_id: str, body: AclChange) -> dict[str, Any]:
    if doc_id not in docs:
        raise HTTPException(404)
    docs[doc_id]["acl"] = [u for u in docs[doc_id]["acl"] if u != body.user]
    _write(doc_id)
    return {"doc_id": doc_id, "acl": docs[doc_id]["acl"]}


@app.post("/ask")
def ask(body: AskIn, authorization: str | None = Header(None)) -> dict[str, Any]:
    user = _user(authorization)
    found = store.similarity_search(body.question, k=4, filter={"acl": {"$like": f"%,{user},%"}})
    context = "\n".join(d.page_content for d in found)
    inputs = {"question": body.question, "context": context}
    if body.session_id:
        answer = chat.invoke(inputs, config={"configurable": {"session_id": f"{user}:{body.session_id}"}})
    else:
        answer = chain.invoke({**inputs, "history": []})
    return {"answer": answer, "sources": [{"doc_id": d.metadata["doc_id"]} for d in found]}
