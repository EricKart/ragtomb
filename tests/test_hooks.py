"""hooks.py: templating, escaping, HTTP and command hooks."""

from __future__ import annotations

import json

import anyio
import httpx
import pytest

from ragtomb.config import Hook
from ragtomb.hooks import TemplateError, env_vars, render, run_hook


def _client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def test_render_whole_placeholder_keeps_type():
    ctx = {"session_id": None, "acl": ["alice", "bob"], "n": 3}
    assert render({"s": "{{session_id}}", "a": "{{acl}}", "n": "{{ n }}"}, ctx) == {"s": None, "a": ["alice", "bob"], "n": 3}


def test_render_interpolates_and_escapes():
    ctx = {"doc_id": "a/b c", "canary": {"text": "Project X's budget"}}
    assert render("id={{doc_id}}", ctx) == "id=a/b c"
    assert render("http://h/docs/{{doc_id}}", ctx, "url") == "http://h/docs/a%2Fb%20c"
    assert render("echo {{canary.text}}", ctx, "shell") == "echo 'Project X'\"'\"'s budget'"


def test_render_unknown_name_is_an_error():
    with pytest.raises(TemplateError):
        render("{{doc_idd}}", {"doc_id": "x"})


def test_env_vars_flatten():
    assert env_vars({"doc_id": "d1", "canary": {"token": "ZEBRA-7F3A"}}) == {
        "RAGTOMB_DOC_ID": "d1",
        "RAGTOMB_CANARY_TOKEN": "ZEBRA-7F3A",
    }








def test_http_create_hook_extracts_id_and_times():
    seen = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(req.content)
        return httpx.Response(201, json={"doc_id": "doc_1"})

    hook = Hook.model_validate({"http": {"method": "POST", "url": "http://t/docs",
                                         "body": {"text": "{{canary.text}}", "acl": ["alice"]}},
                                "id_path": "$.doc_id"})

    async def go():
        async with _client(handler) as c:
            return await run_hook("create", hook, {"canary": {"text": "Project X's"}}, c)

    r = anyio.run(go)
    assert r.ok and r.doc_id == "doc_1" and r.status == 201
    assert seen["body"] == {"text": "Project X's", "acl": ["alice"]}
    assert r.end_ns >= r.start_ns


def test_http_hook_failure_is_not_ok():
    hook = Hook.model_validate({"http": {"method": "DELETE", "url": "http://t/docs/{{doc_id}}"}})

    async def go():
        async with _client(lambda req: httpx.Response(500, text="boom")) as c:
            return await run_hook("delete", hook, {"doc_id": "d"}, c)

    r = anyio.run(go)
    assert not r.ok and r.error == "HTTP 500"


def test_http_hook_missing_id_is_not_ok():
    hook = Hook.model_validate({"http": {"url": "http://t/docs"}, "id_path": "$.id"})

    async def go():
        async with _client(lambda req: httpx.Response(201, json={"doc_id": "x"})) as c:
            return await run_hook("create", hook, {}, c)

    r = anyio.run(go)
    assert not r.ok and "matched nothing" in r.error


def test_command_hook_quotes_values_and_exports_env():
    evil = "x'; echo INJECTED; '"
    hook = Hook.model_validate({"command": 'printf "%s|%s" {{canary.text}} "$RAGTOMB_DOC_ID"'})

    async def go():
        async with _client(lambda r: httpx.Response(200)) as c:
            return await run_hook("cleanup", hook, {"doc_id": "d9", "canary": {"text": evil}}, c)

    r = anyio.run(go)
    assert r.ok, r.error
    assert r.body == f"{evil}|d9"


def test_command_hook_nonzero_and_timeout():
    async def go(cmd, timeout):
        hook = Hook.model_validate({"command": cmd, "timeout": timeout})
        async with _client(lambda r: httpx.Response(200)) as c:
            return await run_hook("delete", hook, {}, c)

    r = anyio.run(go, "echo nope >&2; exit 3", 5)
    assert not r.ok and r.status == 3 and "nope" in r.error
    r = anyio.run(go, "sleep 5", 0.2)
    assert not r.ok and "timed out" in r.error
