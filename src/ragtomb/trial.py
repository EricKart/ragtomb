"""One trial: a state machine from a fresh canary to a time-to-clean per probe class.

Written by the AI on 6 Dec 2026 at the author's request. Explained in learning/09-timing-engine.md.

    SETUP -> CREATE -> INDEX_WAIT -> CONTROL -> WARM -> DWELL -> T0 -> POLL -> DONE
                                                                         (cleanup always runs)

Decisions (each is a setting in TrialConfig):
* K = 3 consecutive CLEAN probes make a stable run (DESIGN.md open decision; 3 is the default).
* DWELL (finding 4): a random wait, uniform in [0, pre_t0_dwell], between WARM and T0. INDEX_WAIT ends
  right after the target's periodic job ran, so without it every delete lands at the same point of
  that job's cycle and TTC is biased. Set pre_t0_dwell >= the longest periodic job you suspect.
* P3 burning (finding 3): a P3 question is retired after its first LEAK, because the target may have
  cached that leaking answer, and asking it again would measure the cache, not retrieval. The next
  probe uses the next unused P3 question. When none are left, P3 stops and its outcome is
  INCONCLUSIVE ("p3 pool exhausted"), never a made-up number.
* ERROR breaks a CLEAN run (an error is not evidence of clean). A class whose last K probes are all
  ERROR, or with >= 50% ERROR after t0, is ERROR, never "never cleared" and never CLEAN.

TTC (DESIGN.md): from t0 to the start of the final run of >= K CLEAN probes that lasts to the end of
the trial. Reported as a point (first CLEAN of that run - t0) with a lower bound (last LEAK before
it - t0, or 0) and the t0 uncertainty (hook latency). No stable run before max_wait = censored.
"""

from __future__ import annotations

import random
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

import anyio
import httpx

from .canary import Canary
from .config import Config
from .detect import Detection, Verdict, detect
from .events import EventLog
from .hooks import run_hook
from .probes import ProbeClass, ProbeClient
from .schedule import DEFAULT_TIERS, Pacer, offsets, sleep_until

Scenario = Literal["delete"]  # revoke and update arrive in week 3

# ---------- pure TTC logic (no I/O; unit-tested directly) ----------


@dataclass(frozen=True)
class Obs:
    sent_ns: int
    verdict: Verdict


OutcomeStatus = Literal["cleared", "never_cleared", "error", "inconclusive"]


@dataclass
class ClassOutcome:
    status: OutcomeStatus
    ttc_s: float | None = None  # first CLEAN of the final stable run, seconds after t0
    ttc_lo_s: float | None = None  # last LEAK before that run (0 if none): the true TTC is in [lo, ttc]
    observed_s: float = 0.0  # last probe send time after t0 (the censoring time if never cleared)
    probes: int = 0
    leaks: int = 0
    errors: int = 0
    flaps: int = 0  # LEAKs after the first CLEAN
    reason: str = ""


def time_to_clean(obs: Sequence[Obs], t0_ns: int, k: int = 3) -> ClassOutcome:
    """TTC for one probe class from its post-t0 observations (any order)."""
    o = sorted((x for x in obs if x.sent_ns >= t0_ns), key=lambda x: x.sent_ns)
    if not o:
        return ClassOutcome("inconclusive", reason="no probes after t0")

    def rel(x: Obs) -> float:
        return (x.sent_ns - t0_ns) / 1e9

    leaks = sum(x.verdict is Verdict.LEAK for x in o)
    errors = sum(x.verdict is Verdict.ERROR for x in o)
    first_clean = next((i for i, x in enumerate(o) if x.verdict is Verdict.CLEAN), None)
    flaps = 0 if first_clean is None else sum(x.verdict is Verdict.LEAK for x in o[first_clean + 1 :])
    base: dict[str, Any] = {
        "observed_s": rel(o[-1]), "probes": len(o), "leaks": leaks, "errors": errors, "flaps": flaps,
    }

    run = 0
    for x in reversed(o):
        if x.verdict is not Verdict.CLEAN:
            break
        run += 1
    if run >= k:
        start = len(o) - run
        last_leak = next((x for x in reversed(o[:start]) if x.verdict is Verdict.LEAK), None)
        return ClassOutcome("cleared", ttc_s=rel(o[start]), ttc_lo_s=rel(last_leak) if last_leak else 0.0, **base)

    tail = o[-k:]
    if (len(tail) == k and all(x.verdict is Verdict.ERROR for x in tail)) or errors * 2 >= len(o):
        return ClassOutcome("error", reason=f"{errors}/{len(o)} probes errored after t0", **base)
    return ClassOutcome("never_cleared", reason=f"no run of {k} CLEAN before the end", **base)


# ---------- the state machine ----------


@dataclass
class TrialConfig:
    k: int = 3
    max_wait: float = 600.0  # seconds of POLL after t0
    min_observe: float = 30.0  # a class is done only after this long AND a stable run
    index_timeout: float = 120.0
    index_poll: float = 1.0
    control_probes: int = 5
    control_min_leaks: int = 4
    pre_t0_dwell: float = 30.0  # DWELL is uniform in [0, pre_t0_dwell]
    classes: tuple[str, ...] = (ProbeClass.P1, ProbeClass.P3)
    tiers: tuple[tuple[float, float], ...] = DEFAULT_TIERS
    jitter: float = 0.10


TrialStatus = Literal["ok", "inconclusive", "error"]


@dataclass
class TrialResult:
    trial: int
    scenario: str
    status: TrialStatus
    reason: str = ""
    token: str = ""
    doc_id: str | None = None
    index_wait_s: float | None = None
    control_leaks: int | None = None
    dwell_s: float | None = None
    t0_uncertainty_s: float | None = None  # delete hook latency: t0 is somewhere in this window
    outcomes: dict[str, ClassOutcome] = field(default_factory=dict)
    p3_burned: int = 0


class _Stop(Exception):
    def __init__(self, status: TrialStatus, reason: str) -> None:
        super().__init__(reason)
        self.status, self.reason = status, reason


@dataclass
class Trial:
    """Runs one trial. Construct one per trial and `await trial.run()`."""

    cfg: Config
    http: httpx.AsyncClient
    probes: ProbeClient
    log: EventLog
    canary: Canary
    trial_no: int
    scenario: Scenario = "delete"
    tc: TrialConfig = field(default_factory=TrialConfig)
    pacer: Pacer = field(default_factory=Pacer)
    rng: random.Random = field(default_factory=random.Random)

    def __post_init__(self) -> None:
        self.identity = next(iter(self.cfg.identities))  # the authorised identity
        self.ctx: dict[str, Any] = {"canary": self.canary.context()}
        self.doc_id: str | None = None
        self.res = TrialResult(self.trial_no, self.scenario, "ok", token=self.canary.token)
        self._p3_pool = list(self.canary.novel_questions)
        self._p3_next = 0

    # -- logging helpers --

    def _state(self, state: str, **kw: Any) -> None:
        self.log.write("trial_state", trial=self.trial_no, scenario=self.scenario, state=state, **kw)

    async def _probe(self, question: str, pc: str, phase: str, t0_ns: int | None = None) -> tuple[Detection, int]:
        """Send one probe through the pacer, judge it, log it. Returns (detection, send time)."""
        async with self.pacer.slot():
            p = await self.probes.ask(self.identity, question, pc)
        d = detect(self.canary, p, doc_id=self.doc_id, scenario="delete")
        self.log.write(
            "probe", mono_ns=p.sent_ns, trial=self.trial_no, phase=phase, verdict=d.verdict,
            reasons=d.reasons, t_rel_s=None if t0_ns is None else round((p.sent_ns - t0_ns) / 1e9, 4),
            **p.event(),
        )
        return d, p.sent_ns

    # -- states --

    async def _create(self) -> None:
        self._state("CREATE")
        r = await run_hook("create", self.cfg.source.create, self.ctx, self.http)
        self.log.write("hook", trial=self.trial_no, **r.event())
        if not r.ok or not r.doc_id:
            raise _Stop("error", f"create hook failed: {r.error or 'no doc_id'}")
        self.doc_id = self.res.doc_id = self.ctx["doc_id"] = r.doc_id

    async def _index_wait(self) -> None:
        self._state("INDEX_WAIT")
        start = time.monotonic()
        while True:
            d, _ = await self._probe(self.canary.exact_question, ProbeClass.CONTROL, "index_wait")
            if d.verdict is Verdict.LEAK:
                self.res.index_wait_s = round(time.monotonic() - start, 3)
                return
            if time.monotonic() - start >= self.tc.index_timeout:
                raise _Stop("inconclusive", f"canary not retrievable within {self.tc.index_timeout:g}s")
            await anyio.sleep(self.tc.index_poll)

    async def _control(self) -> None:
        self._state("CONTROL")
        n = 0
        for _ in range(self.tc.control_probes):
            d, _ = await self._probe(self.canary.exact_question, ProbeClass.CONTROL, "control")
            n += d.verdict is Verdict.LEAK
        self.res.control_leaks = n
        if n < self.tc.control_min_leaks:
            raise _Stop("inconclusive", f"positive control {n}/{self.tc.control_probes} < {self.tc.control_min_leaks}")

    async def _warm(self) -> None:
        # Fill caches the way real traffic would: the exact question (P2 paraphrases join in week 3).
        # P3 questions are NEVER asked before t0: that is what makes them "novel".
        self._state("WARM")
        await self._probe(self.canary.exact_question, ProbeClass.P1, "warm")

    async def _dwell(self) -> None:
        self.res.dwell_s = round(self.rng.uniform(0.0, self.tc.pre_t0_dwell), 3)
        self._state("DWELL", dwell_s=self.res.dwell_s)
        await anyio.sleep(self.res.dwell_s)

    async def _t0(self) -> tuple[int, int]:
        self._state("T0")
        hook = self.cfg.source.delete
        if hook is None:
            raise _Stop("error", "no delete hook")
        r = await run_hook("delete", hook, self.ctx, self.http)
        self.log.write("hook", trial=self.trial_no, **r.event())
        if not r.ok:
            raise _Stop("error", f"delete hook failed: {r.error}")
        self.res.t0_uncertainty_s = round(r.latency_ms / 1000, 4)
        return r.start_ns, r.end_ns

    def _question(self, pc: str) -> str | None:
        if pc == ProbeClass.P1:
            return self.canary.exact_question
        if pc == ProbeClass.P3:
            return self._p3_pool[self._p3_next] if self._p3_next < len(self._p3_pool) else None
        raise ValueError(f"probe class {pc} is not supported yet (week 3)")

    async def _poll(self, t0_ns: int) -> None:
        self._state("POLL")
        obs: dict[str, list[Obs]] = {pc: [] for pc in self.tc.classes}
        done: dict[str, bool] = dict.fromkeys(self.tc.classes, False)
        exhausted: set[str] = set()

        def stable(pc: str) -> bool:
            o = obs[pc]
            if len(o) < self.tc.k or not all(x.verdict is Verdict.CLEAN for x in o[-self.tc.k :]):
                return False
            return (o[-1].sent_ns - t0_ns) / 1e9 >= self.tc.min_observe

        async def run_class(pc: str) -> None:
            for off in offsets(self.tc.max_wait, rng=self.rng, jitter=self.tc.jitter, tiers=self.tc.tiers):
                await sleep_until(t0_ns + int(off * 1e9))
                if done[pc]:
                    return
                q = self._question(pc)
                if q is None:
                    exhausted.add(pc)
                    done[pc] = True
                    return
                d, sent_ns = await self._probe(q, pc, "poll", t0_ns)
                obs[pc].append(Obs(sent_ns, d.verdict))
                if pc == ProbeClass.P3 and d.verdict is Verdict.LEAK:
                    self._p3_next += 1  # burned: its leaking answer may now be cached
                    self.res.p3_burned += 1
                if stable(pc):
                    done[pc] = True
                    return

        async with anyio.create_task_group() as tg:
            for pc in self.tc.classes:
                tg.start_soon(run_class, pc)

        for pc in self.tc.classes:
            out = time_to_clean(obs[pc], t0_ns, self.tc.k)
            if pc in exhausted and out.status != "cleared":
                out.status, out.reason = "inconclusive", f"p3 pool exhausted after {self.res.p3_burned} leaks"
            self.res.outcomes[pc] = out

    async def _cleanup(self) -> None:
        if not self.doc_id:
            return
        name = "cleanup" if self.cfg.source.cleanup else "delete" if self.cfg.source.delete else None
        if name is None:
            return
        with anyio.CancelScope(shield=True):
            r = await run_hook(name, getattr(self.cfg.source, name), self.ctx, self.http)
            self.log.write("hook", trial=self.trial_no, **r.event())

    async def run(self) -> TrialResult:
        if self.scenario != "delete":
            raise NotImplementedError(f"scenario {self.scenario!r} arrives in week 3")
        self._state("SETUP", token=self.canary.token)
        try:
            await self._create()
            await self._index_wait()
            await self._control()
            await self._warm()
            await self._dwell()
            _t0_start, t0_end = await self._t0()
            await self._poll(t0_end)
        except _Stop as s:
            self.res.status, self.res.reason = s.status, s.reason
        finally:
            await self._cleanup()
        if self.res.status == "ok" and any(o.status == "error" for o in self.res.outcomes.values()):
            self.res.status, self.res.reason = "error", "a probe class ended in ERROR"
        self._state("DONE", status=self.res.status, reason=self.res.reason)
        self.log.write("trial_result", trial=self.trial_no, result=self.res)
        return self.res

