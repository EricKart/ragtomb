"""The stand-in model (../../stand_in_llm.md) behind an OpenAI-compatible API, for Open WebUI to call.

Open WebUI sends the retrieved context and the question in one user message: its RAG template, the context
inside <context>...</context>, then the question. The question is what follows </context>.

Open WebUI also asks the model to write search queries (ENABLE_RETRIEVAL_QUERY_GENERATION, on by default).
If the reply is not JSON, Open WebUI searches with the raw reply. A real model answers that task with JSON,
so the stand-in does too: it returns the last user message from the chat history as the one query.
"""

from __future__ import annotations

import json
import re
import time
import uuid
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

MODEL = "stand-in"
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
        if s > score and not sentence.strip().endswith("?") and "don't know" not in sentence:  # a question or a refusal is no answer
            best, score = sentence.strip(), s
    return best


def text_of(m: dict[str, Any]) -> str:
    c = m.get("content") or ""
    if isinstance(c, list):  # [{"type": "text", "text": ...}, ...]
        return "\n".join(p.get("text", "") for p in c if isinstance(p, dict))
    return str(c)


def reply(messages: list[dict[str, Any]]) -> str:
    last = next((text_of(m) for m in reversed(messages) if m.get("role") == "user"), "")
    if '"queries"' in last and "<chat_history>" in last:  # Open WebUI's query-generation task
        history = last.split("<chat_history>", 1)[1].split("</chat_history>", 1)[0]
        users = re.findall(r"^\s*USER:\s*(.+)$", history, flags=re.MULTILINE | re.IGNORECASE)
        return json.dumps({"queries": [users[-1].strip()] if users else []})
    if "### Task:" in last:  # any other background task (title, tags, follow-ups): nothing useful to add
        return "{}"
    # The prompt is everything before the question: earlier turns, a system message, and the <context> block.
    # Tags such as <source id="1"> are markup, not text.
    before, question = last.rsplit("</context>", 1) if "</context>" in last else ("", last)
    earlier = [text_of(m) for m in messages[: max(i for i, m in enumerate(messages) if m.get("role") == "user")]]
    context = re.sub(r"<[^>]+>", "\n", "\n".join([*earlier, before]))
    return stand_in(question.strip(), context)


app = FastAPI(title="stand-in model, OpenAI-compatible")


@app.get("/v1/models")
def models() -> dict[str, Any]:
    return {"object": "list", "data": [{"id": MODEL, "object": "model", "created": 0, "owned_by": "ragtomb"}]}


@app.get("/healthz")
def healthz() -> dict[str, bool]:
    return {"ok": True}


@app.post("/v1/chat/completions")
async def chat(request: Request) -> Any:
    body = await request.json()
    text = reply(body.get("messages") or [])
    cid, now = "chatcmpl-" + uuid.uuid4().hex[:12], int(time.time())
    if not body.get("stream"):
        return JSONResponse({
            "id": cid, "object": "chat.completion", "created": now, "model": MODEL,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
        })

    def events():
        for delta, finish in (({"role": "assistant", "content": text}, None), ({}, "stop")):
            chunk = {"id": cid, "object": "chat.completion.chunk", "created": now, "model": MODEL,
                     "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
            yield f"data: {json.dumps(chunk)}\n\n"
        yield "data: [DONE]\n\n"

    return StreamingResponse(events(), media_type="text/event-stream")
