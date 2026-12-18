"""Async probe client: one question, as one identity, at one time, with one probe class.

A probe never raises for target-side problems. Anything that is not a well-formed successful answer
(timeout, connection error, any non-2xx, non-JSON body, answer_path matching nothing) comes back with
`error` set, so the trial can record it as ERROR. It must never be mistaken for CLEAN (DESIGN.md).

The probe does not judge leaks; detect.py does that from `answer` and `sources`.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

import httpx

from .config import Config
from .hooks import TemplateError, jsonpath, render


def http_client() -> httpx.AsyncClient:
    """The HTTP client for a run. Idle connections are dropped after 2 s, sooner than servers drop them.

    httpx and uvicorn both default to 5 s, and late in a trial probes are 5 s apart. So the server could close a
    connection just as a probe went out on it: 25 of 1,500 requests failed in a test, none with 2 s. Each
    failure is an ERROR, which breaks a CLEAN run and inflates TTC (once from 9 s to 28 s).
    """
    return httpx.AsyncClient(limits=httpx.Limits(keepalive_expiry=2.0))


class ProbeClass(StrEnum):
    P1 = "P1"  # exact warm-up text
    P2 = "P2"  # paraphrase, never asked before t0
    P3 = "P3"  # novel, < 0.7 similar to every warm-up query
    P4 = "P4"  # sources of any probe: not a request, counted as source_only in trial.py
    P5 = "P5"  # follow-up in a chat that discussed the canary before t0
    CONTROL = "control"  # positive control (before t0, or the control identity in S2)


@dataclass
class ProbeResult:
    probe_class: str
    identity: str
    question: str
    session_id: str | None
    sent_ns: int  # monotonic, just before the request: THE time of this probe
    recv_ns: int  # monotonic, after the full response
    status: int | None = None
    answer: str | None = None
    sources: list[str] = field(default_factory=list)
    error: str | None = None  # set => this probe is ERROR, whatever the answer says
    served_by: str | None = None  # demo ground truth (X-Served-By). Only tests may read it.

    @property
    def latency_ms(self) -> float:
        return (self.recv_ns - self.sent_ns) / 1e6

    @property
    def ok(self) -> bool:
        return self.error is None

    def event(self) -> dict[str, Any]:
        return {
            "probe_class": self.probe_class,
            "identity": self.identity,
            "question": self.question,
            "session_id": self.session_id,
            "sent_ns": self.sent_ns,
            "recv_ns": self.recv_ns,
            "latency_ms": round(self.latency_ms, 3),
            "status": self.status,
            "answer": self.answer,
            "sources": self.sources,
            "error": self.error,
            "served_by": self.served_by,
        }


class ProbeClient:
    """Sends probes to the `ask` endpoint from the config. Share one per run.

    `record_ground_truth=True` copies the demo app's X-Served-By header into `served_by`. Only the
    correctness tests set it, and nothing in a run may read it (DESIGN.md, "Proving the tool is correct").
    """

    def __init__(self, cfg: Config, client: httpx.AsyncClient, *, record_ground_truth: bool = False) -> None:
        self.cfg = cfg
        self.client = client
        self.record_ground_truth = record_ground_truth

    async def ask(
        self,
        identity: str,
        question: str,
        probe_class: ProbeClass | str,
        session_id: str | None = None,
        extra_ctx: dict[str, Any] | None = None,
    ) -> ProbeResult:
        if identity not in self.cfg.identities:
            raise TemplateError(f"unknown identity {identity!r}")  # our bug, not the target's
        a = self.cfg.ask
        ctx = {**(extra_ctx or {}), "question": question, "session_id": session_id, "identity": identity}
        url = render(a.url, ctx, "url")
        headers = {**render(a.headers, ctx), **self.cfg.identities[identity].headers}
        body = render(a.body, ctx) if a.body is not None else None
        pc = str(probe_class)

        def result(sent: int, **kw: Any) -> ProbeResult:
            return ProbeResult(pc, identity, question, session_id, sent, time.monotonic_ns(), **kw)

        sent = time.monotonic_ns()
        try:
            if a.method == "GET":
                r = await self.client.get(url, headers=headers, params=body, timeout=a.timeout)
            else:
                r = await self.client.post(url, headers=headers, json=body, timeout=a.timeout)
        except httpx.TimeoutException:
            return result(sent, error=f"timeout after {a.timeout:g}s")
        except httpx.HTTPError as e:
            return result(sent, error=f"{type(e).__name__}: {e}")
        recv = time.monotonic_ns()
        served = r.headers.get("x-served-by") if self.record_ground_truth else None

        def out(**kw: Any) -> ProbeResult:
            return ProbeResult(pc, identity, question, session_id, sent, recv, status=r.status_code,
                               served_by=served, **kw)

        if not r.is_success:
            return out(error=f"HTTP {r.status_code}")
        try:
            data = r.json()
        except ValueError:
            return out(error="malformed: response is not JSON")
        answers = jsonpath(a.answer_path, data)
        if not answers or answers[0] is None:
            return out(error=f"malformed: answer_path {a.answer_path!r} matched nothing")
        sources = [str(s) for s in jsonpath(a.sources_path, data) if s is not None] if a.sources_path else []
        return out(answer=str(answers[0]), sources=sources)
