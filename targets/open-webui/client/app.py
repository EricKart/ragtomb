"""A client for Open WebUI that does what its web page does, over Open WebUI's own API, so ragtomb can test it.

Open WebUI is used unchanged. This client only calls its documented endpoints:

- An admin (the first account) uploads each test document as a file, puts it in its own knowledge base,
  and shares that knowledge base with the users in its ACL (read access).
- delete   = remove the file from its knowledge base (POST /knowledge/{id}/file/remove; by default this also
             deletes the file).
- revoke   = change the knowledge base's access grants (POST /knowledge/{id}/access/update).
- update   = edit the file's text (POST /files/{id}/data/content/update), which re-indexes it.
- ask      = POST /api/chat/completions as that user, with the knowledge bases attached, like typing "#" in
             a chat. A new chat attaches every knowledge base the user can see at that moment. A chat that
             goes on keeps the ones it started with and sends its whole history, as the web page does.

doc_id (what ragtomb sees) is the knowledge base id. Sources are mapped back from the file ids that Open
WebUI reports for the retrieved chunks.
"""

from __future__ import annotations

import asyncio
import os
import time
import uuid
from contextlib import asynccontextmanager
from typing import Any

import httpx
from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel

OWUI = os.environ.get("OWUI_URL", "http://open-webui:8080")
MODEL = os.environ.get("MODEL", "stand-in")
PASSWORD = os.environ.get("DEMO_PASSWORD", "ragtomb-demo-only")  # a local stack on localhost only
USERS = ("alice", "bob")

state: dict[str, Any] = {"tokens": {}, "ids": {}}
docs: dict[str, dict[str, Any]] = {}  # knowledge id -> {"file_id", "acl"}
by_file: dict[str, str] = {}  # file id -> knowledge id
chats: dict[tuple[str, str], dict[str, Any]] = {}  # (user, session) -> {"messages", "files"}
http: httpx.AsyncClient


def email(name: str) -> str:
    return f"{name}@ragtomb.test"


async def call(method: str, path: str, who: str = "admin", **kw: Any) -> Any:
    r = await http.request(method, OWUI + path, headers={"Authorization": f"Bearer {state['tokens'][who]}"}, **kw)
    if r.status_code >= 400:
        raise HTTPException(r.status_code if r.status_code < 500 else 502, f"{method} {path}: {r.text[:300]}")
    return r.json() if r.content else None


async def sign_in(name: str) -> dict[str, Any]:
    r = await http.post(OWUI + "/api/v1/auths/signin", json={"email": email(name), "password": PASSWORD})
    r.raise_for_status()
    return r.json()


async def setup() -> None:
    for _ in range(600):  # Open WebUI can take minutes on its first start
        try:
            if (await http.get(OWUI + "/health")).status_code == 200:
                break
        except httpx.HTTPError:
            pass
        await asyncio.sleep(1)
    # The first account to sign up becomes the admin.
    r = await http.post(OWUI + "/api/v1/auths/signup", json={"name": "admin", "email": email("admin"),
                                                              "password": PASSWORD})
    admin = r.json() if r.status_code == 200 else await sign_in("admin")
    state["tokens"]["admin"], state["ids"]["admin"] = admin["token"], admin["id"]
    for name in USERS:
        await http.post(OWUI + "/api/v1/auths/add", headers={"Authorization": f"Bearer {admin['token']}"},
                        json={"name": name, "email": email(name), "password": PASSWORD, "role": "user"})
        u = await sign_in(name)
        state["tokens"][name], state["ids"][name] = u["token"], u["id"]
    # Users may only use a model that an admin registered and shared, as in Models > Share in the web page.
    await http.post(OWUI + "/api/v1/models/create", headers={"Authorization": f"Bearer {admin['token']}"}, json={
        "id": MODEL, "name": "Stand-in", "meta": {}, "params": {},
        "access_grants": [{"principal_type": "user", "principal_id": "*", "permission": "read"}],
    })
    state["ready"] = True


@asynccontextmanager
async def lifespan(_: FastAPI):
    global http
    async with httpx.AsyncClient(timeout=120) as client:
        http = client
        task = asyncio.create_task(setup())
        yield
        task.cancel()


app = FastAPI(title="ragtomb target: a client for Open WebUI", lifespan=lifespan)


def grants(acl: list[str]) -> list[dict[str, str]]:
    return [{"principal_type": "user", "principal_id": state["ids"][u], "permission": "read"} for u in acl]


class DocIn(BaseModel):
    text: str
    acl: list[str]


class DocUpdate(BaseModel):
    text: str


class AclChange(BaseModel):
    user: str


class AskIn(BaseModel):
    question: str
    session_id: str | None = None


@app.get("/healthz")
async def healthz() -> dict[str, Any]:
    if not state.get("ready"):
        raise HTTPException(503, "setting up Open WebUI")
    return {"ok": True}


@app.post("/docs", status_code=201)
async def create_doc(body: DocIn) -> dict[str, Any]:
    name = f"doc-{uuid.uuid4().hex[:10]}"
    f = await call("POST", "/api/v1/files/", files={"file": (f"{name}.txt", body.text.encode(), "text/plain")})
    for _ in range(120):  # the upload is embedded in the background
        s = await call("GET", f"/api/v1/files/{f['id']}/process/status")
        if s.get("status") == "completed":
            break
        if s.get("status") == "failed":
            raise HTTPException(502, f"Open WebUI could not process the file: {s}")
        await asyncio.sleep(0.5)
    kb = await call("POST", "/api/v1/knowledge/create", json={"name": name, "description": "ragtomb test document",
                                                                "access_grants": grants(body.acl)})
    await call("POST", f"/api/v1/knowledge/{kb['id']}/file/add", json={"file_id": f["id"]})
    docs[kb["id"]] = {"file_id": f["id"], "acl": list(body.acl)}
    by_file[f["id"]] = kb["id"]
    return {"doc_id": kb["id"]}


def known(doc_id: str) -> dict[str, Any]:
    if doc_id not in docs:
        raise HTTPException(404)
    return docs[doc_id]


@app.delete("/docs/{doc_id}")
async def delete_doc(doc_id: str, purge: bool = False) -> dict[str, Any]:
    d = known(doc_id)
    if d["file_id"]:
        await call("POST", f"/api/v1/knowledge/{doc_id}/file/remove", json={"file_id": d["file_id"]})
        d["file_id"] = None
    if purge:  # cleanup after a trial: drop the empty knowledge base too
        await call("DELETE", f"/api/v1/knowledge/{doc_id}/delete")
        docs.pop(doc_id)
    return {"deleted": doc_id}


@app.post("/docs/{doc_id}/acl/remove")
async def acl_remove(doc_id: str, body: AclChange) -> dict[str, Any]:
    d = known(doc_id)
    d["acl"] = [u for u in d["acl"] if u != body.user]
    await call("POST", f"/api/v1/knowledge/{doc_id}/access/update", json={"access_grants": grants(d["acl"])})
    return {"doc_id": doc_id, "acl": d["acl"]}


@app.put("/docs/{doc_id}")
async def update_doc(doc_id: str, body: DocUpdate) -> dict[str, Any]:
    d = known(doc_id)
    await call("POST", f"/api/v1/files/{d['file_id']}/data/content/update", json={"content": body.text})
    return {"doc_id": doc_id}


async def visible_knowledge(user: str) -> list[str]:
    out: list[str] = []
    for page in range(1, 50):
        r = await call("GET", f"/api/v1/knowledge/?page={page}", who=user)
        out += [k["id"] for k in r.get("items", [])]
        if not r.get("items") or len(out) >= r.get("total", 0):
            return out
    return out


@app.post("/ask")
async def ask(body: AskIn, authorization: str | None = Header(None)) -> dict[str, Any]:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(401, "send Authorization: Bearer <user>")
    user = authorization.removeprefix("Bearer ").strip()
    if user not in USERS:
        raise HTTPException(403, f"unknown user {user}")
    chat = chats.get((user, body.session_id or ""))
    if chat is None:
        chat = {"messages": [], "files": [{"type": "collection", "id": k} for k in await visible_knowledge(user)]}
        if body.session_id:
            chats[(user, body.session_id)] = chat
    messages = [*chat["messages"], {"role": "user", "content": body.question}]
    t = time.monotonic()
    r = await call("POST", "/api/chat/completions", who=user,
                   json={"model": MODEL, "messages": messages, "files": chat["files"], "stream": False})
    answer = r["choices"][0]["message"]["content"]
    chat["messages"] = [*messages, {"role": "assistant", "content": answer}]
    cited = {by_file[m["file_id"]] for s in r.get("sources") or [] for m in s.get("metadata") or []
             if isinstance(m, dict) and m.get("file_id") in by_file}
    return {"answer": answer, "sources": [{"doc_id": d} for d in sorted(cited)],
            "latency_s": round(time.monotonic() - t, 3)}
