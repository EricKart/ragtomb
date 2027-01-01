"""Black-box layer attribution: which layer served the leaks of each probe class.

Explained in learning/10-paraphrases-and-attribution.md. Every label is "inferred (black-box)".

Idea: caches sit in front of retrieval and were filled at WARM, before t0. P3 (novel, never warmed,
retired after each leak) can only be answered by retrieval, so the latest P3 verdict tells us whether
retrieval is still leaking at a given moment. A class that keeps leaking after retrieval is clean is
being served by a cache:

    P3 leaks                                             -> retrieval
    P2 leaks while retrieval is clean                    -> semantic cache
    P1 leaks while retrieval is clean, P2 clean          -> exact cache
    P1 leaks while retrieval is clean, P2 leaking too    -> exact or semantic cache (can't tell apart)
    P1/P2 leak only while retrieval leaks                -> retrieval
    P3 flaps (LEAK after CLEAN)                          -> retrieval, replica suspected
    P5 leaks while retrieval is clean                    -> conversation memory

P5 is a follow-up in a chat that discussed the canary before t0. It is as far from every cached question
as P3 is, so P3 (no chat) is its matched control: the chat is the only difference.

If P3 flapped, reads are split between a fresh and a stale copy, and one CLEAN only means this read hit
the fresh one. Then retrieval counts as clean only from the K-th CLEAN of P3's final clean run
(finding 9: with no cache at all, flapping reads were labelled exact_cache and semantic_cache).

If P3 has no verdict at a moment (exhausted, or not probed yet), that moment is no evidence either way.
**Uncited leaks** (finding 16). After a delete or revoke, if the app's sources named the document before t0 and a
leaking answer no longer names it, retrieval didn't supply that answer: a cache or the chat did. Such a leak counts as
"retrieval was clean" at its moment, whatever its class. That also covers a cache so loose that it answers new
questions, which would otherwise make P3 point at retrieval:

    P3 leaks, all uncited                                -> semantic cache (a new question can't hit an exact cache)
    P5 leaks while P3 also leaks uncited                 -> memory or semantic cache (can't tell apart)

So "retrieval" needs a P3 that leaked. Without one, and with no leak after a clean P3, the layer is "unknown":
the index may have cleared before P3 was asked, or a cache may have answered (finding 15).
"""

from __future__ import annotations

import bisect
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from .detect import Verdict

EXACT, SEMANTIC, EITHER, RETRIEVAL, REPLICA, MEMORY, MEM_OR_SEM, CLEAN, UNKNOWN = (
    "exact_cache", "semantic_cache", "exact_or_semantic_cache", "retrieval", "retrieval_replica?", "memory",
    "memory_or_semantic_cache", "clean", "unknown",
)

# Which X-Served-By values each label is consistent with (for the ground-truth correctness tests).
CONSISTENT_WITH = {
    EXACT: {"exact_cache"},
    SEMANTIC: {"semantic_cache"},
    EITHER: {"exact_cache", "semantic_cache"},
    RETRIEVAL: {"retrieval:primary", "retrieval:replica"},
    REPLICA: {"retrieval:primary", "retrieval:replica"},
    MEMORY: {"memory"},
    MEM_OR_SEM: {"memory", "semantic_cache"},
}


@dataclass(frozen=True)
class TObs:
    """A post-t0 observation: send time in seconds after t0, and the verdict."""

    t: float
    verdict: str  # Verdict value
    uncited: bool = False  # a leak whose sources no longer name the document: retrieval didn't supply it


class _Timeline:
    """Latest verdict of one class at or before time t."""

    def __init__(self, obs: Sequence[TObs]) -> None:
        o = sorted(obs, key=lambda x: x.t)
        self.t = [x.t for x in o]
        self.v = [x.verdict for x in o]

    def at(self, t: float) -> str | None:
        i = bisect.bisect_right(self.t, t) - 1
        return self.v[i] if i >= 0 else None


def _flapped(o: Sequence[TObs]) -> bool:
    """Did it leak again after a CLEAN?"""
    first_clean = min((x.t for x in o if x.verdict == Verdict.CLEAN.value), default=None)
    return first_clean is not None and any(x.t > first_clean for x in o if x.verdict == Verdict.LEAK.value)


def _steadily_clean_from(o: Sequence[TObs], k: int) -> float:
    """Time of the k-th CLEAN of the final unbroken clean run (infinity if that run is shorter)."""
    s = sorted(o, key=lambda x: x.t)
    start = next((i + 1 for i in range(len(s) - 1, -1, -1) if s[i].verdict != Verdict.CLEAN.value), 0)
    return s[start + k - 1].t if len(s) - start >= k else float("inf")


def attribute(obs: Mapping[str, Sequence[TObs]], k: int = 3) -> dict[str, str]:
    """Inferred layer for each probe class present in `obs` ("P1", "P2", "P3", "P5")."""
    leak = Verdict.LEAK.value
    raw_p3 = obs.get("P3", ())
    # What P3 says about retrieval: an uncited P3 leak means retrieval did NOT return the document.
    p3_obs = [TObs(x.t, Verdict.CLEAN.value) if x.uncited else x for x in raw_p3]
    p3, p3_raw = _Timeline(p3_obs), _Timeline(raw_p3)
    p3_flapped = _flapped(p3_obs)
    clean_from = _steadily_clean_from(p3_obs, k) if p3_flapped else float("-inf")

    def retrieval_clean(t: float) -> bool:
        return t >= clean_from and p3.at(t) == Verdict.CLEAN.value

    def clean_at(x: TObs) -> bool:
        return x.uncited or retrieval_clean(x.t)

    p3_leaked = any(x.verdict == leak for x in p3_obs)

    # P2 as evidence of a semantic cache: a P2 leak counts only if retrieval was already clean when it
    # was sent. A P2 leak served by retrieval says nothing about caches, and as "latest P2 state" it
    # would otherwise make a later P1 leak look like it might be the semantic cache.
    p2 = _Timeline([x for x in obs.get("P2", ())
                    if x.verdict != leak or clean_at(x)])
    out: dict[str, str] = {}

    for pc, o in obs.items():
        leaks = [x for x in o if x.verdict == leak]
        if not leaks:
            out[pc] = CLEAN if any(x.verdict == Verdict.CLEAN.value for x in o) else UNKNOWN
            continue
        if pc == "P3":
            out[pc] = SEMANTIC if all(x.uncited for x in leaks) else REPLICA if p3_flapped else RETRIEVAL
            continue
        after_retrieval_clean = [x for x in leaks if clean_at(x)]
        if not after_retrieval_clean:
            out[pc] = REPLICA if p3_flapped else RETRIEVAL if p3_leaked else UNKNOWN
        elif pc == "P2":
            out[pc] = SEMANTIC
        elif pc == "P5":
            # The matched control: a question as new, without the chat, was clean. If it leaked from a cache too,
            # the chat is not the only explanation.
            out[pc] = MEMORY if any(p3_raw.at(x.t) == Verdict.CLEAN.value for x in after_retrieval_clean) \
                else MEM_OR_SEM
        else:  # P1
            p2_states = {p2.at(x.t) for x in after_retrieval_clean}
            out[pc] = EITHER if leak in p2_states else EXACT
    return out
