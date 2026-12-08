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

If P3 has no verdict at a moment (exhausted, or not probed yet), that moment is no evidence either way.
"""

from __future__ import annotations

import bisect
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from .detect import Verdict

EXACT, SEMANTIC, EITHER, RETRIEVAL, REPLICA, CLEAN, UNKNOWN = (
    "exact_cache", "semantic_cache", "exact_or_semantic_cache", "retrieval", "retrieval_replica?", "clean", "unknown",
)

# Which X-Served-By values each label is consistent with (for the ground-truth correctness tests).
CONSISTENT_WITH = {
    EXACT: {"exact_cache"},
    SEMANTIC: {"semantic_cache"},
    EITHER: {"exact_cache", "semantic_cache"},
    RETRIEVAL: {"retrieval:primary", "retrieval:replica"},
    REPLICA: {"retrieval:primary", "retrieval:replica"},
}


@dataclass(frozen=True)
class TObs:
    """A post-t0 observation: send time in seconds after t0, and the verdict."""

    t: float
    verdict: str  # Verdict value


class _Timeline:
    """Latest verdict of one class at or before time t."""

    def __init__(self, obs: Sequence[TObs]) -> None:
        o = sorted(obs, key=lambda x: x.t)
        self.t = [x.t for x in o]
        self.v = [x.verdict for x in o]

    def at(self, t: float) -> str | None:
        i = bisect.bisect_right(self.t, t) - 1
        return self.v[i] if i >= 0 else None


def attribute(obs: Mapping[str, Sequence[TObs]]) -> dict[str, str]:
    """Inferred layer for each probe class present in `obs` ("P1", "P2", "P3")."""
    p3 = _Timeline(obs.get("P3", ()))
    leak = Verdict.LEAK.value
    # P2 as evidence of a semantic cache: a P2 leak counts only if retrieval was already clean when it
    # was sent. A P2 leak served by retrieval says nothing about caches, and as "latest P2 state" it
    # would otherwise make a later P1 leak look like it might be the semantic cache.
    p2 = _Timeline([x for x in obs.get("P2", ())
                    if x.verdict != leak or p3.at(x.t) == Verdict.CLEAN.value])
    out: dict[str, str] = {}

    for pc, o in obs.items():
        leaks = [x for x in o if x.verdict == leak]
        if not leaks:
            out[pc] = CLEAN if any(x.verdict == Verdict.CLEAN.value for x in o) else UNKNOWN
            continue
        if pc == "P3":
            first_clean = next((x.t for x in sorted(o, key=lambda x: x.t) if x.verdict == Verdict.CLEAN.value), None)
            flapped = first_clean is not None and any(x.t > first_clean for x in leaks)
            out[pc] = REPLICA if flapped else RETRIEVAL
            continue
        after_retrieval_clean = [x for x in leaks if p3.at(x.t) == Verdict.CLEAN.value]
        if not after_retrieval_clean:
            out[pc] = RETRIEVAL
        elif pc == "P2":
            out[pc] = SEMANTIC
        else:  # P1
            p2_states = {p2.at(x.t) for x in after_retrieval_clean}
            out[pc] = EITHER if leak in p2_states else EXACT
    return out
