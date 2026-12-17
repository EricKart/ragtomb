"""HTTP and command hooks with {{...}} templating from the trial context.

Templating rules
----------------
* `{{name}}` and `{{a.b}}` look up the trial context (canary.*, doc_id, identity, question, session_id).
* A string that is exactly one placeholder becomes the raw value, so `"{{session_id}}"` with None sends
  JSON null and a list stays a list. Otherwise values are interpolated as text.
* An unknown name is an error, never an empty string: a typo must not silently send a wrong request.
* In URLs, values are percent-encoded. In shell commands, values are shell-quoted (the canary text
  contains an apostrophe, and a value must never be able to inject shell syntax). Command hooks also get
  the context as RAGTOMB_* environment variables, which is the safest way for a script to read it.

Timing
------
Each call records `start_ns` (just before sending) and `end_ns` (just after the response) on the
monotonic clock. For the delete/revoke hook, end_ns of a successful call is t0, and start_ns gives the
lower bound on the lag (DESIGN.md, "t0").
"""

from __future__ import annotations

import os
import re
import shlex
import time
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Literal
from urllib.parse import quote

import anyio
import httpx
from jsonpath_ng import parse as _jp_parse

from .config import Hook, HttpCall

_PH = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*)\s*\}\}")
_WHOLE = re.compile(r"^\s*" + _PH.pattern + r"\s*$")

Escape = Literal["none", "url", "shell"]


class TemplateError(KeyError):
    pass


def lookup(ctx: dict[str, Any], dotted: str) -> Any:
    cur: Any = ctx
    for part in dotted.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            raise TemplateError(f"template variable {{{{{dotted}}}}} is not in the trial context")
    return cur


def _as_text(v: Any) -> str:
    return "" if v is None else str(v)


def render(obj: Any, ctx: dict[str, Any], escape: Escape = "none") -> Any:
    """Fill {{...}} placeholders in a string, or recursively in dicts and lists."""
    if isinstance(obj, dict):
        return {render(k, ctx, escape): render(v, ctx, escape) for k, v in obj.items()}
    if isinstance(obj, list):
        return [render(x, ctx, escape) for x in obj]
    if not isinstance(obj, str):
        return obj
    if escape == "none" and (m := _WHOLE.match(obj)):
        return lookup(ctx, m.group(1))

    def one(m: re.Match[str]) -> str:
        s = _as_text(lookup(ctx, m.group(1)))
        if escape == "url":
            return quote(s, safe="")
        if escape == "shell":
            return shlex.quote(s)
        return s

    return _PH.sub(one, obj)


def uses_placeholder(obj: Any, name: str) -> bool:
    """Does any string in obj contain {{name}}?"""
    if isinstance(obj, dict):
        return any(uses_placeholder(x, name) for kv in obj.items() for x in kv)
    if isinstance(obj, list):
        return any(uses_placeholder(x, name) for x in obj)
    return isinstance(obj, str) and any(m.group(1) == name for m in _PH.finditer(obj))


@lru_cache(maxsize=256)
def _compiled(expr: str) -> Any:
    return _jp_parse(expr)


def jsonpath(expr: str, data: Any) -> list[Any]:
    """All matches of a JSONPath expression ($.answer, $.sources[*].doc_id)."""
    return [m.value for m in _compiled(expr).find(data)]


def env_vars(ctx: dict[str, Any], prefix: str = "RAGTOMB_") -> dict[str, str]:
    """Flatten the context into RAGTOMB_DOC_ID, RAGTOMB_CANARY_TOKEN, ... for command hooks."""
    out: dict[str, str] = {}

    def walk(d: dict[str, Any], key: str) -> None:
        for k, v in d.items():
            name = f"{key}{k}".upper()
            if isinstance(v, dict):
                walk(v, name + "_")
            elif isinstance(v, (list, tuple)):
                out[name] = "\n".join(map(_as_text, v))
            else:
                out[name] = _as_text(v)

    walk(ctx, prefix)
    return out


@dataclass
class HookResult:
    name: str  # create | delete | revoke | grant | update | cleanup
    kind: Literal["http", "command"]
    ok: bool  # 2xx for http, exit code 0 for command
    start_ns: int
    end_ns: int
    status: int | None = None  # HTTP status or process exit code
    body: Any = None  # parsed JSON if possible, else text (truncated)
    doc_id: str | None = None  # from id_path, for create
    error: str | None = None

    @property
    def latency_ms(self) -> float:
        return (self.end_ns - self.start_ns) / 1e6

    def event(self) -> dict[str, Any]:
        """Fields for the event log. Never includes headers (they may hold secrets)."""
        return {
            "hook": self.name,
            "hook_kind": self.kind,
            "ok": self.ok,
            "status": self.status,
            "start_ns": self.start_ns,
            "end_ns": self.end_ns,
            "latency_ms": round(self.latency_ms, 3),
            "doc_id": self.doc_id,
            "error": self.error,
        }


_MAX_BODY = 2000


def _parse_body(text: str) -> Any:
    import json

    try:
        return json.loads(text)
    except (ValueError, TypeError):
        return text[:_MAX_BODY]


def _extract_id(hook: Hook, body: Any) -> tuple[str | None, str | None]:
    """(doc_id, error)."""
    if not hook.id_path:
        return None, None
    try:
        found = jsonpath(hook.id_path, body) if not isinstance(body, str) else []
    except Exception as e:  # noqa: BLE001
        return None, f"id_path {hook.id_path!r} failed: {e}"
    if not found:
        return None, f"id_path {hook.id_path!r} matched nothing in the response"
    return str(found[0]), None


async def _run_http(name: str, hook: Hook, call: HttpCall, ctx: dict[str, Any], client: httpx.AsyncClient) -> HookResult:
    url = render(call.url, ctx, "url")
    headers = {k: _as_text(v) for k, v in render(call.headers, ctx).items()}
    body = render(call.body, ctx) if call.body is not None else None
    start = time.monotonic_ns()
    try:
        r = await client.request(call.method, url, headers=headers, json=body, timeout=hook.timeout)
    except httpx.HTTPError as e:
        return HookResult(name, "http", False, start, time.monotonic_ns(), error=f"{type(e).__name__}: {e}")
    end = time.monotonic_ns()
    parsed = _parse_body(r.text)
    ok = r.is_success
    doc_id, id_err = _extract_id(hook, parsed) if ok else (None, None)
    return HookResult(
        name, "http", ok and id_err is None, start, end, status=r.status_code, body=parsed, doc_id=doc_id,
        error=id_err or (None if ok else f"HTTP {r.status_code}"),
    )


async def _run_command(name: str, hook: Hook, ctx: dict[str, Any]) -> HookResult:
    assert hook.command is not None
    cmd = render(hook.command, ctx, "shell")
    env = {**os.environ, **env_vars(ctx)}
    start = time.monotonic_ns()
    try:
        with anyio.fail_after(hook.timeout):
            p = await anyio.run_process(cmd, env=env, check=False)
    except TimeoutError:
        return HookResult(name, "command", False, start, time.monotonic_ns(), error=f"timed out after {hook.timeout:g}s")
    except OSError as e:
        return HookResult(name, "command", False, start, time.monotonic_ns(), error=str(e))
    end = time.monotonic_ns()
    out = p.stdout.decode(errors="replace").strip()
    ok = p.returncode == 0
    doc_id: str | None = None
    id_err: str | None = None
    if ok and hook.id_path:
        doc_id, id_err = _extract_id(hook, _parse_body(out))
    elif ok and name == "create" and out:
        doc_id = out.splitlines()[-1].strip()  # no id_path: last stdout line is the id
    err = id_err
    if not ok:
        err = f"exit {p.returncode}: {p.stderr.decode(errors='replace').strip()[-500:]}"
    return HookResult(name, "command", ok and id_err is None, start, end, status=p.returncode,
                      body=out[:_MAX_BODY], doc_id=doc_id, error=err)


async def run_hook(name: str, hook: Hook, ctx: dict[str, Any], client: httpx.AsyncClient) -> HookResult:
    """Run one source hook. Never raises for target-side failures; check `.ok` and `.error`.

    Raises TemplateError for a config mistake (unknown {{variable}}), since that is our bug, not the
    target's, and must stop the run rather than be recorded as a failed hook.
    """
    if hook.http is not None:
        return await _run_http(name, hook, hook.http, ctx, client)
    return await _run_command(name, hook, ctx)
