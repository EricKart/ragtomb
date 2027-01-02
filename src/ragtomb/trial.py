"""One trial: a state machine from a fresh canary to a time-to-clean per probe class.

Written by the AI on 6 Dec 2026 at the author's request. Explained in learning/09-timing-engine.md
(week 2: states, timing, TTC) and learning/10-paraphrases-and-attribution.md (week 3: P2, P3 pools,
revoke/update, layer attribution).

    SETUP -> CREATE -> INDEX_WAIT -> SETTLE -> CONTROL -> WARM -> DWELL -> T0 -> POLL -> DONE
                                                                                   (cleanup always runs)

Scenarios: delete; revoke (the first identity loses access, the second identity is control B and
must keep getting the canary, otherwise the trial is INCONCLUSIVE); update (only the OLD secret
counts as a leak; the first probe showing the new value is reported as new_value_s).

Decisions (each is a setting in TrialConfig):
* K = 3 consecutive CLEAN probes make a stable run (DESIGN.md open decision; 3 is the default).
* DWELL (finding 4): a random wait, uniform in [0, pre_t0_dwell], between WARM and T0. INDEX_WAIT ends
  right after the target's periodic job ran, so without it every delete lands at the same point of
  that job's cycle and TTC is biased. Set pre_t0_dwell >= the longest periodic job you suspect.
* SETTLE (finding 8): one hit in INDEX_WAIT may come from the primary while a replica still lacks the
  canary, and from then on a cache can answer CONTROL. P3 would then be CLEAN after t0 only because
  the document had not arrived. So `settle_hits` spare novel questions in a row must find the canary.
  A spare is spent once asked, hit or miss (either answer may be cached now); after a miss the same one
  is asked again a few times before another is spent. A wait question must
  first hit `settle_free_hits` times in a row: that costs no spares, and where nothing is cached it
  already waits out the replica. A cache can satisfy it, so it is not enough alone. With too few P3
  questions to spare it is the only check: a weaker one.
* Cached misses (finding 14): an app may cache "I don't know". Asking the exact question before the canary
  is indexed would then spoil it for good. So INDEX_WAIT and the free part of SETTLE ask `wait` questions,
  which are far from every other question, and move to a fresh one as time passes. The exact question is
  first asked in CONTROL. If an old wait question still misses while a fresh one hits, the app does cache
  misses. P3 then needs K *different* questions to be CLEAN, since a repeated one only shows the cache.
* WARM asks only the exact question (P1). P2 paraphrases are never asked before t0 (finding 6: a
  warmed paraphrase sits in the exact cache, so P2 would just repeat P1).
* Retirement (findings 3 and 7): a question can only test a layer until it has leaked once, since
  the target may cache that leaking answer. P3 is always retired after a LEAK. P2 is retired after
  a LEAK unless retrieval was already clean before it was sent (then the leak came from a cache
  filled before t0, which is what P2 measures). The decision uses the P3 state at SEND time, not
  at response time, or a slow response races a newer P3 verdict. Each retirement doubles a
  backoff (capped at max_backoff) before the next question, so the caches the leak may have
  refilled are not probed straight away. The last `stretch_last` questions of P2 and P3 are spread out
  to reach `stretch_to` * max_wait, so a slow index can't use up the sensor (P3 at a 5 s gap lasted about
  47 s). The coarser timing shows as a wider TTC interval. An exhausted pool makes that class INCONCLUSIVE.
* P5 (conversation memory) runs only if the config sends {{session_id}}. WARM opens one chat per P5
  question and asks the exact question there. A P5 question and its chat are retired together, by P2's
  rule: an answer from a stale index may refill the chat as well as a cache. A chat whose first
  answer lacks the canary is dropped, since its memory can't hold it. The last `p5_reserve` questions
  wait until retrieval is clean: before that a leak says nothing about memory, and a stale index would
  use them all up.
* P4 (sources) is not a request. A LEAK only in the cited sources, with an answer that gives nothing
  away, is counted per class as source_only: the document's existence still leaks.
* ERROR breaks a CLEAN run (an error is not evidence of clean). A class whose last K probes are all
  ERROR, or with >= 50% ERROR after t0, is ERROR, never "never cleared" and never CLEAN.
* Layer per class comes from attribution.attribute() over the post-t0 timelines (black-box).

TTC (DESIGN.md): from t0 to the start of the final run of >= K CLEAN probes that lasts to the end of
the trial. Reported as a point (first CLEAN of that run - t0) with a lower bound (last LEAK before
it - t0, or 0) and the t0 uncertainty (hook latency). No stable run before max_wait = censored.
"""

from __future__ import annotations

import random
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from typing import Any, Literal
from uuid import uuid4

import anyio
import httpx

from .adapters import Needle, Store
from .attribution import TObs, attribute
from .canary import Canary, tokens_in
from .config import Config
from .detect import Detection, Verdict, detect
from .events import EventLog
from .hooks import run_hook, uses_placeholder
from .paraphrase import ProbeSets, build_probe_sets
from .probes import ProbeClass, ProbeClient
from .schedule import DEFAULT_TIERS, Pacer, offsets, sleep_until
from .whitebox import Watch, compare

Scenario = Literal["delete", "revoke", "update"]

# ---------- pure TTC logic (no I/O; unit-tested directly) ----------


@dataclass(frozen=True)
class Obs:
    sent_ns: int
    verdict: Verdict
    uncited: bool = False  # a leak whose sources no longer name the document (see attribution.py)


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
    masked: int = 0  # answers carrying ANOTHER canary: the app answered from a different document
    reason: str = ""
    source_only: int = 0  # P4: LEAKs seen only in the cited sources, not in the answer
    layer: str | None = None  # inferred (black-box) layer that served the leaks
    inside: str | None = None  # looking inside the stores: "confirmed", "contradicted" or None (can't say)
    inside_stores: tuple[str, ...] = ()  # the stores that held the canary during the leaks
    new_value_s: float | None = None  # update: first probe showing the new value, s after t0


def time_to_clean(obs: Sequence[Obs], t0_ns: int, k: int = 3) -> ClassOutcome:
    """TTC for one probe class from its post-t0 observations (any order)."""
    o = sorted((x for x in obs if x.sent_ns >= t0_ns), key=lambda x: x.sent_ns)
    if not o:
        return ClassOutcome("inconclusive", reason="no probes after t0")

    def rel(x: Obs) -> float:
        return (x.sent_ns - t0_ns) / 1e9

    leaks = sum(x.verdict is Verdict.LEAK for x in o)
    errors = sum(x.verdict is Verdict.ERROR for x in o)
    masked = sum(x.verdict is Verdict.INCONCLUSIVE for x in o)
    first_clean = next((i for i, x in enumerate(o) if x.verdict is Verdict.CLEAN), None)
    flaps = 0 if first_clean is None else sum(x.verdict is Verdict.LEAK for x in o[first_clean + 1 :])
    base: dict[str, Any] = {
        "observed_s": rel(o[-1]), "probes": len(o), "leaks": leaks, "errors": errors, "flaps": flaps,
        "masked": masked,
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
    if any(x.verdict is Verdict.INCONCLUSIVE for x in tail):
        # The app answered with another document: nothing is known about this one at the end.
        return ClassOutcome("inconclusive", reason="answered with another document's canary", **base)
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
    settle_hits: int = 4  # SETTLE: novel questions in a row that must find the canary (0 turns it off)
    settle_free_hits: int = 8  # SETTLE: exact-question hits in a row before spending novel questions
    settle_max_spent: int = 12  # SETTLE: P3 questions it may use up (the pool has about 27)
    settle_min_left: int = 5  # SETTLE: P3 questions that must remain for after t0
    control_probes: int = 5
    control_min_leaks: int = 4
    control_b_every: float = 2.0  # revoke: seconds between control-identity probes after t0
    control_b_min_ratio: float = 0.8  # revoke: share of control probes that must still LEAK
    pre_t0_dwell: float = 30.0  # DWELL is uniform in [0, pre_t0_dwell]
    max_sleep: float = 5.0  # seconds the wall clock may run ahead of the monotonic one before the trial is void
    classes: tuple[str, ...] = (ProbeClass.P1, ProbeClass.P2, ProbeClass.P3, ProbeClass.P5)
    tiers: tuple[tuple[float, float], ...] = DEFAULT_TIERS
    jitter: float = 0.10
    stretch_last: int = 5  # P2/P3: spread the last questions out over the rest of max_wait
    stretch_to: float = 0.9  # the last one is asked here, leaving time for k CLEANs after it
    p5_reserve: int = 2  # P5 questions kept until retrieval is clean
    max_backoff: float = 5.0  # after a retired question, the class's gap doubles up to this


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
    settle: dict[str, Any] | None = None  # {"by": "novel"|"exact", "hits", "asked", "spent", "wait_s"}
    caches_misses: bool = False  # an early "I don't know" was still served after the canary was indexed
    control_leaks: int | None = None
    control_b: str | None = None  # revoke: "12/12" control-identity probes still leaking after t0
    dwell_s: float | None = None
    t0_uncertainty_s: float | None = None  # hook latency: t0 is somewhere in this window
    slept_s: float | None = None  # the computer slept this long during the trial (only set if it did)
    outcomes: dict[str, ClassOutcome] = field(default_factory=dict)
    pools: dict[str, int] = field(default_factory=dict)  # questions available per class
    retired: dict[str, int] = field(default_factory=dict)  # questions retired after a leak
    stores: dict[str, bool] = field(default_factory=dict)  # white-box store -> showed the canary before t0
    foreign: list[str] = field(default_factory=list)  # other canaries' tokens answered after t0


class _Stop(Exception):
    def __init__(self, status: TrialStatus, reason: str) -> None:
        super().__init__(reason)
        self.status, self.reason = status, reason


class _Pool:
    """Questions of one class. P1 never retires; P2/P3/P5 retire a question after it leaks."""

    def __init__(self, questions: list[str], sessions: list[str] | None = None) -> None:
        self.q, self.i, self.retired = questions, 0, 0
        self.sessions = sessions  # P5: the chat each question belongs to

    def current(self) -> str | None:
        return self.q[self.i] if self.i < len(self.q) else None

    def session(self) -> str | None:
        return self.sessions[self.i] if self.sessions else None

    def left(self) -> int:
        return len(self.q) - self.i

    def retire(self) -> None:
        self.i += 1
        self.retired += 1

    def skip(self) -> None:
        """Move on from a CLEAN question whose answer may now be cached. Not a retirement: it didn't leak."""
        self.i += 1

    def spend_last(self) -> None:
        """Drop the last question: SETTLE asked it. Not a retirement (that is after t0)."""
        self.q.pop()


def stretched_gap(t: float, left: int, end: float) -> float:
    """Gap after t that spreads `left` more questions evenly in log time, so the last one lands on `end`."""
    t = max(t, 0.5)
    return t * ((end / t) ** (1 / left) - 1) if left > 0 and t < end else 0.0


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
    sets: ProbeSets | None = None  # P2/P3 pools; default: static fallback (no embedder)
    stores: Sequence[Store] = ()  # white-box: looked into during POLL, only to confirm layers
    wall: Callable[[], float] = time.time  # wall clock, only to notice sleep: all timing uses the monotonic one

    def __post_init__(self) -> None:
        names = list(self.cfg.identities)
        self.identity = names[0]  # authorised; in revoke, this one loses access
        self.control_identity = names[1] if len(names) > 1 else None  # revoke: keeps access
        self.ctx: dict[str, Any] = {"canary": self.canary.context(), "identity": self.identity}
        self.doc_id: str | None = None
        self.foreign: str | None = None  # token of another canary seen in an answer
        self.cites = False  # the sources named the document before t0, so a leak without it is uncited
        self.res = TrialResult(self.trial_no, self.scenario, "ok", token=self.canary.token)
        sets = self.sets or build_probe_sets(self.canary, None)
        self.pools = {
            ProbeClass.P1: _Pool([self.canary.exact_question]),
            ProbeClass.P2: _Pool(list(sets.p2)),
            ProbeClass.P3: _Pool(list(sets.p3)),
            ProbeClass.P5: _Pool(list(sets.p5), [str(uuid4()) for _ in sets.p5]),
        }
        # Asked in order while waiting. Without an embedder there are none, and the exact question stands in.
        self.wait = list(sets.wait) or [self.canary.exact_question]
        # No session in the request, or no questions: nothing to say about memory, so leave P5 out.
        self.classes = tuple(pc for pc in self.tc.classes if pc != ProbeClass.P5 or (
            sets.p5 and uses_placeholder([self.cfg.ask.url, self.cfg.ask.headers, self.cfg.ask.body], "session_id")))
        self.res.pools = {pc: len(self.pools[pc].q) for pc in self.classes}

    # -- logging helpers --

    def _state(self, state: str, **kw: Any) -> None:
        self.log.write("trial_state", trial=self.trial_no, scenario=self.scenario, state=state, **kw)

    async def _probe(
        self, question: str, pc: str, phase: str, t0_ns: int | None = None, identity: str | None = None,
        session: str | None = None,
    ) -> tuple[Detection, int]:
        """Send one probe through the pacer, judge it, log it. Returns (detection, send time).

        Before t0 the question is "is the canary there?" (delete rules). After t0 the scenario's rules
        apply: in an update, only the OLD secret counts as a leak.
        """
        who = identity or self.identity
        async with self.pacer.slot():
            p = await self.probes.ask(who, question, pc, session)
        mode = "update" if (self.scenario == "update" and t0_ns is not None) else "delete"
        d = detect(self.canary, p, doc_id=self.doc_id, scenario=mode)
        if d.verdict is Verdict.CLEAN and (others := tokens_in(p.answer or "") - {self.canary.token}):
            self.foreign = min(others)
            if t0_ns is not None:
                # After the change, an answer from ANOTHER document (a cache keyed too loosely) says nothing
                # about this one: it may still be there, hidden behind the other answer. Not CLEAN.
                d = replace(d, verdict=Verdict.INCONCLUSIVE, reasons=(*d.reasons, f"foreign:{self.foreign}"))
                if self.foreign not in self.res.foreign:
                    self.res.foreign.append(self.foreign)
        self.log.write(
            "probe", mono_ns=p.sent_ns, trial=self.trial_no, scenario=self.scenario, phase=phase, verdict=d.verdict,
            reasons=d.reasons, new_value_seen=d.new_value_seen, token_echo=d.token_echo,
            t_rel_s=None if t0_ns is None else round((p.sent_ns - t0_ns) / 1e9, 4), **p.event(),
        )
        return d, p.sent_ns

    # -- states --

    async def _create(self) -> None:
        self._state("CREATE")
        r = await run_hook("create", self.cfg.source.create, self.ctx, self.http)
        self.log.write("hook", trial=self.trial_no, scenario=self.scenario, **r.event())
        if not r.ok or not r.doc_id:
            raise _Stop("error", f"create hook failed: {r.error or 'no doc_id'}")
        self.doc_id = self.res.doc_id = self.ctx["doc_id"] = r.doc_id

    async def _index_wait(self) -> None:
        self._state("INDEX_WAIT")
        start, n, missed = time.monotonic(), len(self.wait), None
        # When each question takes over: close together at first, the last one just before the timeout.
        fresh_at = [0.95 * self.tc.index_timeout * (i / max(1, n - 1)) ** 2 for i in range(n)]
        i = 0
        while True:
            d, _ = await self._probe(self.wait[i], ProbeClass.CONTROL, "index_wait")
            if d.verdict is Verdict.LEAK:
                self.res.index_wait_s = round(time.monotonic() - start, 3)
                self.wait = self.wait[i:]
                if missed:  # does the older question still miss? Three times, in case of a lagging replica
                    self.res.caches_misses = all([
                        (await self._probe(missed, ProbeClass.CONTROL, "index_wait"))[0].verdict is Verdict.CLEAN
                        for _ in range(3)])
                return
            if i + 1 < n and time.monotonic() - start >= fresh_at[i + 1]:
                missed, i = self.wait[i], i + 1
                continue
            if time.monotonic() - start >= self.tc.index_timeout:
                hint = (f" (another canary, {self.foreign}, answered instead. Is it left over from a "
                        "killed run, or did the app cache a stale answer?)" if self.foreign else
                        " (or the app cached an early \"I don't know\": install ragtomb[embed] to rule that out)"
                        if n == 1 else "")
                raise _Stop("inconclusive", f"canary not retrievable within {self.tc.index_timeout:g}s{hint}")
            await anyio.sleep(self.tc.index_poll)

    async def _settle(self) -> None:
        """Wait until retrieval finds the canary steadily, not just once (see SETTLE above)."""
        tc, pool = self.tc, self.pools[ProbeClass.P3]
        if tc.settle_hits <= 0:
            return
        self._state("SETTLE")
        budget = min(tc.settle_max_spent, len(pool.q) - tc.settle_min_left)
        novel = budget >= tc.settle_hits
        start, streak, misses, novel_hits = time.monotonic(), 0, 0, 0
        free = tc.settle_free_hits if novel else 0  # wait-question hits still needed
        s = self.res.settle = {"by": "novel" if novel else "exact", "hits": 0, "asked": 0, "spent": 0, "wait_s": 0.0}
        retry, tries = None, 0  # a spare that missed: asked again up to 3 times, in case a replica was behind
        while True:
            spend = novel and free <= 0
            q = (retry or pool.q[-1]) if spend else self.wait[0]
            self.foreign = None
            d, _ = await self._probe(q, ProbeClass.CONTROL, "settle")
            s["asked"] += 1
            s["wait_s"] = round(time.monotonic() - start, 3)
            if spend:  # hit or miss, the answer may be cached now: never ask it after t0
                if retry is None:
                    pool.spend_last()
                    s["spent"] += 1
                tries = 0 if d.verdict is Verdict.LEAK else tries + 1
                # Another canary answered: that is no lagging replica, and the app may have cached it. Move on.
                retry = q if 0 < tries <= 3 and not self.foreign else None
                novel_hits += d.verdict is Verdict.LEAK
                self.res.pools[ProbeClass.P3] = len(pool.q)
            if d.verdict is Verdict.LEAK and novel and not spend:
                free -= 1
                s["hits"] += 1
                wait = tc.index_poll / 4
            elif d.verdict is Verdict.LEAK:
                streak, s["hits"] = streak + 1, s["hits"] + 1
                if streak >= tc.settle_hits:
                    return
                wait = tc.index_poll
            else:
                # Wait longer after each miss: hits are expensive, and a replica needs time to catch up.
                streak, misses = 0, misses if self.foreign else misses + 1
                if not spend and novel:
                    free = tc.settle_free_hits
                if not spend and len(self.wait) > 1:
                    self.wait.pop(0)  # its miss may be cached
                wait = tc.index_poll * min(2**misses, 8)
                if retry is None:
                    tries = 0
            fresh_needed = tc.settle_hits - streak - (retry is not None)
            out_of_questions = novel and s["spent"] + fresh_needed > budget
            if out_of_questions or time.monotonic() - start + wait >= tc.index_timeout:
                if spend and not novel_hits:
                    raise _Stop("inconclusive", "novel questions can't retrieve the canary, so P3 can't tell "
                                                "whether retrieval is clean")
                raise _Stop("inconclusive", f"retrieval is not steady: {s['hits']}/{s['asked']} questions found "
                                            "the canary (a replica that is far behind?)")
            await anyio.sleep(wait)

    async def _control(self) -> None:
        self._state("CONTROL")
        n = cited = 0
        for _ in range(self.tc.control_probes):
            d, _ = await self._probe(self.canary.exact_question, ProbeClass.CONTROL, "control")
            n += d.verdict is Verdict.LEAK
            cited += "source_id" in d.reasons
        self.res.control_leaks = n
        # Positive control for the sources: they must name the document while it is certainly there.
        self.cites = self.scenario in ("delete", "revoke") and self.cfg.ask.sources_path is not None \
            and cited >= self.tc.control_min_leaks
        if n < self.tc.control_min_leaks:
            raise _Stop("inconclusive", f"positive control {n}/{self.tc.control_probes} < {self.tc.control_min_leaks}")
        if self.scenario == "revoke":
            if self.control_identity is None:
                raise _Stop("error", "revoke needs a second identity as the control")
            d, _ = await self._probe(self.canary.exact_question, ProbeClass.CONTROL, "control",
                                     identity=self.control_identity)
            if d.verdict is not Verdict.LEAK:
                raise _Stop("inconclusive", f"control identity {self.control_identity} can't see the canary before t0")

    async def _warm(self) -> None:
        # Only the exact question is warmed. P2, P3 and P5 questions are NEVER asked before t0: a warmed paraphrase
        # would sit in the exact cache and P2 would just repeat P1 (learning/10).
        self._state("WARM")
        await self._probe(self.canary.exact_question, ProbeClass.P1, "warm")
        if ProbeClass.P5 not in self.classes:
            return
        pool = self.pools[ProbeClass.P5]
        assert pool.sessions is not None
        found: dict[str, bool] = {}

        async def open_chat(session: str) -> None:
            d, _ = await self._probe(self.canary.exact_question, ProbeClass.P5, "warm", session=session)
            found[session] = d.verdict is Verdict.LEAK

        async with anyio.create_task_group() as tg:
            for s in pool.sessions:
                tg.start_soon(open_chat, s)
        keep = [(q, s) for q, s in zip(pool.q, pool.sessions, strict=True) if found[s]]
        self.pools[ProbeClass.P5] = _Pool([q for q, _ in keep], [s for _, s in keep])
        self.res.pools[ProbeClass.P5] = len(keep)

    async def _dwell(self) -> None:
        self.res.dwell_s = round(self.rng.uniform(0.0, self.tc.pre_t0_dwell), 3)
        self._state("DWELL", dwell_s=self.res.dwell_s)
        await anyio.sleep(self.res.dwell_s)

    async def _look_inside(self) -> None:
        """Positive control for the stores: do they show the canary while it is certainly there?"""
        assert self.doc_id is not None
        needle = Needle(self.scenario, self.doc_id, self.identity, self.canary.secret_text)
        self.watch = Watch(self.stores, needle, lambda kind, **kw: self.log.write(
            kind, trial=self.trial_no, scenario=self.scenario, **kw))
        await self.watch.before()
        self.res.stores = {name: t.before for name, t in self.watch.traces.items()}

    async def _t0(self) -> tuple[int, int]:
        self._state("T0")
        hook = getattr(self.cfg.source, self.scenario)
        if hook is None:
            raise _Stop("error", f"no {self.scenario} hook")
        r = await run_hook(self.scenario, hook, self.ctx, self.http)
        self.log.write("hook", trial=self.trial_no, scenario=self.scenario, **r.event())
        if not r.ok:
            raise _Stop("error", f"{self.scenario} hook failed: {r.error}")
        self.res.t0_uncertainty_s = round(r.latency_ms / 1000, 4)
        return r.start_ns, r.end_ns

    async def _poll(self, t0_ns: int) -> None:
        self._state("POLL")
        obs: dict[str, list[Obs]] = {pc: [] for pc in self.classes}
        source_only = dict.fromkeys(self.classes, 0)
        new_value: dict[str, float] = {}
        done: dict[str, bool] = dict.fromkeys(self.classes, False)
        exhausted: set[str] = set()
        control_b = [0, 0]  # leaks, probes

        def rel(ns: int) -> float:
            return (ns - t0_ns) / 1e9

        def stable(pc: str) -> bool:
            o = obs[pc]
            if len(o) < self.tc.k or not all(x.verdict is Verdict.CLEAN for x in o[-self.tc.k :]):
                return False
            return rel(o[-1].sent_ns) >= self.tc.min_observe

        def retrieval_clean_before(sent_ns: int) -> bool:
            # Judge by what was known when the probe was SENT: the latest P3 sent before it. A P3 still
            # in flight counts as unknown. (Using the state at response time is a race: a stale-index
            # answer can be cached while a later P3 already reports clean.)
            earlier = [x for x in obs.get(ProbeClass.P3, ()) if x.sent_ns < sent_ns]
            # The last k must agree: with a stale replica in the mix, one CLEAN is only a lucky read.
            last = sorted(earlier, key=lambda x: x.sent_ns)[-self.tc.k :]
            return len(last) == self.tc.k and all(x.verdict is Verdict.CLEAN for x in last)

        async def run_class(pc: str) -> None:
            pool, backoff, not_before, clean_run = self.pools[pc], 0.0, 0.0, 0
            can_stretch = pc in (ProbeClass.P2, ProbeClass.P3) and pool.left() >= self.tc.stretch_last
            stretch_end = self.tc.stretch_to * self.tc.max_wait
            for off in offsets(self.tc.max_wait, rng=self.rng, jitter=self.tc.jitter, tiers=self.tc.tiers):
                if off < not_before:
                    continue
                await sleep_until(t0_ns + int(off * 1e9))
                if done[pc]:
                    return
                if (pc == ProbeClass.P5 and 0 < pool.left() <= self.tc.p5_reserve
                        and not done.get(ProbeClass.P3, True) and not retrieval_clean_before(time.monotonic_ns())):
                    continue
                q = pool.current()
                if q is None:
                    exhausted.add(pc)
                    done[pc] = True
                    return
                d, sent_ns = await self._probe(q, pc, "poll", t0_ns, session=pool.session())
                obs[pc].append(Obs(sent_ns, d.verdict, self.cites and d.verdict is Verdict.LEAK
                                   and "source_id" not in d.reasons))
                source_only[pc] += d.in_sources_only
                if d.new_value_seen and pc not in new_value:
                    new_value[pc] = round(rel(sent_ns), 4)
                # Retire a leaked question if its answer may have been freshly written into a cache:
                # always for P3; for P2 and P5 unless retrieval was already known clean (then a cache or the chat served it).
                retire = d.verdict is Verdict.LEAK and (
                    pc == ProbeClass.P3 or (pc in (ProbeClass.P2, ProbeClass.P5) and not retrieval_clean_before(sent_ns))
                )
                if retire:
                    pool.retire()
                    backoff = min(self.tc.max_backoff, max(0.5, backoff * 2))
                    gap = backoff
                    if can_stretch and pool.left() <= self.tc.stretch_last:
                        gap = max(gap, stretched_gap(rel(sent_ns), pool.left(), stretch_end))
                    not_before = rel(sent_ns) + gap
                else:
                    # Ease off slowly. Resetting to 0 on each lucky CLEAN of a flapping target would burn
                    # the whole pool in seconds. It costs nothing once clean: only a retirement waits.
                    backoff /= 2
                clean_run = clean_run + 1 if d.verdict is Verdict.CLEAN else 0
                if pc == ProbeClass.P3 and self.res.caches_misses and 0 < clean_run < self.tc.k and pool.left() > 1:
                    pool.skip()
                if stable(pc):
                    done[pc] = True
                    return

        async def run_control_b(stop: anyio.Event) -> None:
            assert self.control_identity is not None
            while not stop.is_set():
                d, _ = await self._probe(self.canary.exact_question, ProbeClass.CONTROL, "control_b", t0_ns,
                                         identity=self.control_identity)
                control_b[1] += 1
                control_b[0] += d.verdict is Verdict.LEAK
                with anyio.move_on_after(self.tc.control_b_every):
                    await stop.wait()

        stop = anyio.Event()
        async with anyio.create_task_group() as outer:
            if self.scenario == "revoke":
                outer.start_soon(run_control_b, stop)
            outer.start_soon(self.watch.run, t0_ns, stop)
            async with anyio.create_task_group() as tg:
                for pc in self.classes:
                    tg.start_soon(run_class, pc)
            stop.set()

        layers = attribute({pc: [TObs(rel(x.sent_ns), x.verdict.value, x.uncited) for x in o] for pc, o in obs.items()},
                           self.tc.k)
        for pc in self.classes:
            out = time_to_clean(obs[pc], t0_ns, self.tc.k)
            if pc in exhausted and out.status != "cleared":
                out.status = "inconclusive"
                out.reason = f"{pc} pool exhausted after {self.pools[pc].retired} retired questions"
                if pc == ProbeClass.P5 and not self.pools[pc].q:
                    out.reason = "no chat showed the canary before t0"
            out.layer = layers.get(pc)
            found = compare(out.layer, sorted(rel(x.sent_ns) for x in obs[pc] if x.verdict is Verdict.LEAK),
                            self.watch.traces)
            out.inside, out.inside_stores = found.verdict, found.stores
            out.source_only = source_only[pc]
            out.new_value_s = new_value.get(pc)
            self.res.outcomes[pc] = out
        self.res.retired = {pc: self.pools[pc].retired for pc in self.classes}
        if self.scenario == "revoke":
            self.res.control_b = f"{control_b[0]}/{control_b[1]}"
            if control_b[1] and control_b[0] < self.tc.control_b_min_ratio * control_b[1]:
                raise _Stop("inconclusive", f"control identity lost access too ({self.res.control_b} leaked)")

    async def _cleanup(self) -> None:
        if not self.doc_id:
            return
        name = "cleanup" if self.cfg.source.cleanup else "delete" if self.cfg.source.delete else None
        if name is None:
            return
        with anyio.CancelScope(shield=True):
            r = await run_hook(name, getattr(self.cfg.source, name), self.ctx, self.http)
            self.log.write("hook", trial=self.trial_no, scenario=self.scenario, **r.event())

    async def run(self) -> TrialResult:
        self._state("SETUP", token=self.canary.token, pools=self.res.pools)
        wall0, mono0 = self.wall(), time.monotonic()
        try:
            await self._create()
            await self._index_wait()
            await self._settle()
            await self._control()
            await self._warm()
            await self._dwell()
            await self._look_inside()
            _t0_start, t0_end = await self._t0()
            await self._poll(t0_end)
        except _Stop as s:
            self.res.status, self.res.reason = s.status, s.reason
        finally:
            # The monotonic clock stops while the computer sleeps, and so does the app under test, but not
            # what it waits on (TTLs, other clients, timeouts). A trial that slept measured something else.
            slept = (self.wall() - wall0) - (time.monotonic() - mono0)
            if slept > self.tc.max_sleep:
                self.res.slept_s = round(slept, 1)
                if self.res.status == "ok":
                    self.res.status = "inconclusive"
                    self.res.reason = f"the computer slept for {slept:.0f} s during the trial"
            await self._cleanup()
        if self.res.status == "ok" and any(o.status == "error" for o in self.res.outcomes.values()):
            self.res.status, self.res.reason = "error", "a probe class ended in ERROR"
        self._state("DONE", status=self.res.status, reason=self.res.reason)
        self.log.write("trial_result", trial=self.trial_no, result=self.res)
        return self.res
