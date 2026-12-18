"""`ragtomb check`: a dry run of one canary against the target, before any real trial.

Steps (each reported as a Step, stopping at the first failure that makes later steps meaningless):
  1. create hook returns success and a doc_id
  2. every identity can ask, and the answer (and sources, if configured) paths resolve
  3. the canary becomes retrievable: its doc_id shows up in sources within `index_timeout`
     (only with `ask.sources_path`; the full positive control uses detect.py once it exists)
  4. cleanup (or delete) removes the canary; always runs once the create succeeded

Check probes use a fresh canary and never touch a real run's event log.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from itertools import chain, cycle, repeat

import anyio
import httpx

from .canary import Canary, make_canary
from .config import Config
from .hooks import run_hook
from .paraphrase import static_questions
from .probes import ProbeClass, ProbeClient


@dataclass
class Step:
    name: str
    ok: bool | None  # None = skipped
    detail: str


async def run_checks(
    cfg: Config,
    *,
    client: httpx.AsyncClient,
    canary: Canary | None = None,
    index_timeout: float = 120.0,
    poll_interval: float = 1.0,
    on_step: Callable[[Step], None] = lambda s: None,
) -> list[Step]:
    steps: list[Step] = []

    def add(name: str, ok: bool | None, detail: str) -> Step:
        s = Step(name, ok, detail)
        steps.append(s)
        on_step(s)
        return s

    c = canary or make_canary()
    ctx: dict = {"canary": c.context()}
    pc = ProbeClient(cfg, client)

    r = await run_hook("create", cfg.source.create, ctx, client)
    if not r.ok or not r.doc_id:
        add("create hook", False, r.error or "succeeded but returned no doc_id (set id_path)")
        return steps
    ctx["doc_id"] = r.doc_id
    add("create hook", True, f"doc_id={r.doc_id} in {r.latency_ms:.0f} ms")

    try:
        all_ok = True
        for ident in cfg.identities:
            p = await pc.ask(ident, c.exact_question, ProbeClass.CONTROL)
            if not p.ok:
                all_ok = False
                add(f"ask as {ident}", False, p.error or "")
            else:
                src = f", {len(p.sources)} sources" if cfg.ask.sources_path else ", no sources_path configured"
                add(f"ask as {ident}", True, f"HTTP {p.status} in {p.latency_ms:.0f} ms{src}")
        if not all_ok:
            return steps

        if not cfg.ask.sources_path:
            add("canary retrievable", None, "skipped: needs ask.sources_path (or detect.py, week 2)")
        else:
            ident = next(iter(cfg.identities))
            start = time.monotonic()
            # Every other poll uses new words: an app may cache "I don't know" for a question asked too early.
            others = cycle(static_questions(c))
            for q in chain.from_iterable(zip(repeat(c.exact_question), others)):  # never ends
                p = await pc.ask(ident, q, ProbeClass.CONTROL)
                waited = time.monotonic() - start
                if p.ok and r.doc_id in p.sources:
                    add("canary retrievable", True, f"doc_id in sources after {waited:.1f} s (as {ident})")
                    break
                if waited >= index_timeout:
                    why = p.error or f"sources were {p.sources[:5]}"
                    add("canary retrievable", False, f"not in sources after {index_timeout:g} s; {why}")
                    break
                await anyio.sleep(poll_interval)
    finally:
        hook_name = "cleanup" if cfg.source.cleanup else "delete" if cfg.source.delete else None
        if hook_name is None:
            add("cleanup", None, f"no cleanup or delete hook: remove {r.doc_id} by hand")
        else:
            with anyio.CancelScope(shield=True):  # clean up even if the check was interrupted
                h = await run_hook(hook_name, getattr(cfg.source, hook_name), ctx, client)
            add(f"cleanup ({hook_name} hook)", h.ok, h.error or f"removed {r.doc_id}")
    return steps
