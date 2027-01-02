"""A RAG app built the way the LlamaIndex docs show document management: files in a folder are the source, an
IngestionPipeline with a docstore syncs them into Qdrant, and a chat engine keeps a memory per conversation.
ragtomb tests it over HTTP.

Switches (environment):
  DOCSTORE_STRATEGY=upserts   the pipeline's docstore_strategy; "upserts" is the library default,
                              "upserts_and_delete" also removes documents that are gone from the source
  SYNC_INTERVAL=20            seconds between pipeline runs, like a scheduled sync job
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Header, HTTPException
from llama_index.core import Settings, SimpleDirectoryReader, VectorStoreIndex
from llama_index.core.chat_engine import CondensePlusContextChatEngine
from llama_index.core.ingestion import DocstoreStrategy, IngestionPipeline
from llama_index.core.llms import CompletionResponse, CustomLLM, LLMMetadata
from llama_index.core.llms.callbacks import llm_completion_callback
from llama_index.core.memory import ChatMemoryBuffer
from llama_index.core.node_parser import SentenceSplitter
from llama_index.core.storage.docstore import SimpleDocumentStore
from llama_index.core.vector_stores import MetadataFilter, MetadataFilters
from llama_index.embeddings.fastembed import FastEmbedEmbedding
from llama_index.vector_stores.qdrant import QdrantVectorStore
from pydantic import BaseModel
from qdrant_client import QdrantClient

SRC = Path(os.environ.get("SOURCE_DIR", "/data/source"))
SRC.mkdir(parents=True, exist_ok=True)
STRATEGY = DocstoreStrategy(os.environ.get("DOCSTORE_STRATEGY", "upserts"))
SYNC = float(os.environ.get("SYNC_INTERVAL", "20"))

Settings.embed_model = FastEmbedEmbedding(model_name="sentence-transformers/all-MiniLM-L6-v2")
client = QdrantClient(url=os.environ.get("QDRANT_URL", "http://localhost:6333"))
vector_store = QdrantVectorStore(client=client, collection_name="docs")
pipeline = IngestionPipeline(transformations=[SentenceSplitter(), Settings.embed_model], vector_store=vector_store,
                             docstore=SimpleDocumentStore(), docstore_strategy=STRATEGY)


# ---------- the stand-in model (see ../stand_in_llm.md) ----------

NAME = re.compile(r"\b[A-Z]{3,}-[A-Z0-9]{3,}\b")
WORD = re.compile(r"[a-z0-9]+")
STOP = {
    "the", "a", "an", "of", "for", "to", "in", "is", "are", "was", "what", "which", "who", "how",
    "many", "much", "can", "could", "you", "tell", "me", "at", "most", "please", "share", "give",
    "this", "that", "it", "its", "and", "or", "on", "with", "by", "as", "be", "i", "do", "does", "about",
}


def answer_from(question: str, text: str) -> str:
    names = set(NAME.findall(question))
    want = {w for w in WORD.findall(question.lower()) if w not in STOP}
    best, score = "I don't know.", 0
    for sentence in re.split(r"(?<=[.!?])\s+|\n+", text):
        if names and not names & set(NAME.findall(sentence)):
            continue
        s = len(want & set(WORD.findall(sentence.lower())))
        if s > score and "don't know" not in sentence and question.strip() not in sentence:
            best, score = sentence.strip(), s
    return best


class StandInLLM(CustomLLM):
    """Repeats the sentence of the prompt that answers the last question, or says it doesn't know."""

    @property
    def metadata(self) -> LLMMetadata:
        return LLMMetadata(model_name="stand-in")

    @llm_completion_callback()
    def complete(self, prompt: str, formatted: bool = False, **kw: Any) -> CompletionResponse:
        # LlamaIndex puts the question last ("Query: ..." or the user's last message).
        lines = [x for x in prompt.strip().splitlines() if x.strip()]
        question = next((x.split(":", 1)[1] for x in reversed(lines)
                         if x.lower().startswith(("query:", "user:", "question:"))), lines[-1] if lines else "")
        return CompletionResponse(text=answer_from(question, prompt))

    @llm_completion_callback()
    def stream_complete(self, prompt: str, formatted: bool = False, **kw: Any):
        yield self.complete(prompt)


Settings.llm = StandInLLM()


# ---------- the sync job ----------

def sync_once() -> None:
    files = [p for p in SRC.glob("*.txt")]
    docs = SimpleDirectoryReader(input_files=files, filename_as_id=True,
                                 file_metadata=_metadata).load_data() if files else []
    pipeline.run(documents=docs)


def _metadata(path: str) -> dict[str, Any]:
    p = Path(path)
    acl = json.loads(p.with_suffix(".acl").read_text()) if p.with_suffix(".acl").exists() else []
    return {"doc_id": p.stem, "acl": acl}


def _sync_forever() -> None:
    while True:
        try:
            sync_once()
        except Exception as e:  # noqa: BLE001  (keep syncing; a test must see a stuck sync as a leak)
            print("sync failed:", repr(e), flush=True)
        time.sleep(SYNC)


threading.Thread(target=_sync_forever, daemon=True).start()
index = VectorStoreIndex.from_vector_store(vector_store)
chats: dict[str, CondensePlusContextChatEngine] = {}

app = FastAPI(title="ragtomb target: LlamaIndex + Qdrant")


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


def _files(doc_id: str) -> tuple[Path, Path]:
    if not re.fullmatch(r"[A-Za-z0-9_-]+", doc_id):
        raise HTTPException(400, "bad doc_id")
    return SRC / f"{doc_id}.txt", SRC / f"{doc_id}.acl"


@app.get("/healthz")
def healthz() -> dict[str, Any]:
    return {"ok": True, "docstore_strategy": STRATEGY.value, "sync_interval": SYNC}


@app.post("/docs", status_code=201)
def create_doc(body: DocIn) -> dict[str, Any]:
    doc_id = body.doc_id or "doc_" + uuid.uuid4().hex[:12]
    text, acl = _files(doc_id)
    acl.write_text(json.dumps(body.acl))
    text.write_text(body.text)
    return {"doc_id": doc_id}


@app.put("/docs/{doc_id}")
def update_doc(doc_id: str, body: DocUpdate) -> dict[str, Any]:
    text, _ = _files(doc_id)
    if not text.exists():
        raise HTTPException(404)
    text.write_text(body.text)
    return {"doc_id": doc_id}


@app.delete("/docs/{doc_id}")
def delete_doc(doc_id: str) -> dict[str, Any]:
    text, acl = _files(doc_id)
    if not text.exists():
        raise HTTPException(404)
    text.unlink()
    acl.unlink(missing_ok=True)
    return {"deleted": doc_id}


@app.post("/docs/{doc_id}/acl/remove")
def acl_remove(doc_id: str, body: AclChange) -> dict[str, Any]:
    text, acl = _files(doc_id)
    if not text.exists():
        raise HTTPException(404)
    users = [u for u in json.loads(acl.read_text()) if u != body.user]
    acl.write_text(json.dumps(users))
    return {"doc_id": doc_id, "acl": users}


@app.post("/ask")
def ask(body: AskIn, authorization: str | None = Header(None)) -> dict[str, Any]:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(401, "send Authorization: Bearer <user>")
    user = authorization.removeprefix("Bearer ").strip()
    filters = MetadataFilters(filters=[MetadataFilter(key="acl", value=user)])
    retriever = index.as_retriever(similarity_top_k=4, filters=filters)
    if body.session_id:
        key = f"{user}:{body.session_id}"
        if key not in chats:
            chats[key] = CondensePlusContextChatEngine.from_defaults(
                retriever, memory=ChatMemoryBuffer.from_defaults(token_limit=3000))
        r = chats[key].chat(body.question)
    else:
        r = index.as_query_engine(similarity_top_k=4, filters=filters).query(body.question)
    return {"answer": str(r), "sources": [{"doc_id": n.node.metadata.get("doc_id")} for n in r.source_nodes]}
