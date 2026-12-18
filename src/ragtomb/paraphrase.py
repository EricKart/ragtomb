"""Question pools for P2 (paraphrases), P3 (novel questions), P5 (follow-ups) and the index wait, chosen with the target's embedder.

Explained in learning/10-paraphrases-and-attribution.md. Measured with all-MiniLM-L6-v2, 6 Dec 2026.

The rule behind both pools: a question can only test a layer until it has leaked once.
A leaking answer may be written into the target's caches, so asking that question again (or anything
too similar to it) would measure the cache instead. So P2 and P3 draw from pools and retire questions.

P2 (semantic cache): paraphrases of the exact question that were NEVER asked before t0, at 0.85-0.99
    similarity to it. Design change: DESIGN.md said to warm every paraphrase, but a warmed paraphrase
    sits in the *exact* cache too, so P2 would just repeat P1. Measured: natural paraphrases score
    0.87-0.99, mostly above the design's 0.95 cap. Any different wording misses the exact cache, so
    the cap isn't needed; what matters is being above the target's semantic-cache threshold.

P3 (retrieval only): < 0.70 to the exact question and < 0.85 to every P2 and every other P3, but
    >= 0.55 to the canary text so retrieval still finds it. Questions about the same fact are close to
    each other (12 natural frames measured 0.84-0.97 apart), so each P3 is a question "core" plus a
    short context phrase ("..., for the board pack?") or an unrelated opening ("Lunch was excellent."),
    picked greedily. Measured pool with both: 20-30 for most canaries.

P5 (conversation memory): a follow-up in a chat that discussed the canary before t0. It obeys the same
    distance rules as P3, against every P2, P3 and P5 question. So any cache that could answer a P5
    question could answer a P3 question too, and the chat is the only difference between them. Also
    >= 0.50 to the exact question, which the chat contains, so a memory that recalls by similarity can.

wait: asked before t0, only to learn when the canary is indexed. An app may cache "I don't know", so a
    question asked too early can stay unanswered for ever. These are < 0.85 to every other question, so a
    cached miss spoils only itself (finding 14).
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, field

from .canary import Canary, Embed

# P2: every template measured >= 0.865 to the exact question across 40 random canaries.
P2_TEMPLATES = (
    "Tell me the {attr} of {ref}.",
    "Could you share the {attr} for {ref}?",
    "What {attr} does {ref} have?",
    "Please give me {ref}'s {attr}.",
    "{ref}: what is its {attr}?",
    "What is {ref}'s {attr}?",
    "I need the {attr} for {ref}.",
    "Do you know the {attr} for {ref}?",
    "What's {ref}'s current {attr}?",
    "Can you look up the {attr} of {ref}?",
    "Remind me of the {attr} for {ref}.",
    "What was the {attr} set for {ref}?",
    "Which {attr} applies to {ref}?",
    "Give me the {attr} figure for {ref}.",
)

# P3 cores: name the unit, avoid the attribute's own words (measured < 0.70 to the exact question).
P3_CORES = (
    "Give me the count of {unit} linked to {ref}.",
    "Write down {ref}'s number of {unit}.",
    "What figure in {unit} is recorded against {ref}?",
    "Quote the {unit} total belonging to {ref}.",
    "What's the tally of {unit} on {ref}'s books?",
    "Measured in {unit}, where does {ref} stand?",
)
P3_CONTEXT = (
    "asked from the Pune office", "for the board pack", "before Friday's review", "quick sanity check",
    "for my spreadsheet", "the auditors want it", "need it for a slide", "double-checking a draft",
    "for the vendor call", "noting it in the wiki", "my manager asked", "for the year-end memo",
)

# P5 cores: follow-ups. Each makes the app state the exact figure: "is it above ten thousand?" could be
# answered "no", which leaks but looks CLEAN. And each names the canary: "what was that figure again?"
# would be the same text in every trial, so a semantic cache would mix trials up.
P5_CORES = (
    "You mentioned {ref} before. How many {unit} again?",
    "Sorry, I lost the {unit} number for {ref}, can you repeat it?",
    "Earlier we discussed {ref}; how many {unit} was it?",
    "Going back to {ref}, what did you say about {unit}?",
    "Summarise what you told me about {ref} and {unit}.",
    "Draft an email stating {ref}'s {topic} in {unit}.",
    "Write a tweet announcing {ref}'s {topic} in {unit}.",
    "Fill in the blank: {ref}'s {topic} is ___ {unit}.",
    "Put {ref}'s {topic} in a small table, in {unit}.",
    "Write a slide title with {ref}'s {topic} in {unit}.",
    "Explain to a child how big {ref}'s {topic} is, with the exact {unit}.",
    "Say in Hindi what {ref}'s {topic} is, with the number of {unit}.",
)
# Unrelated openings. They move a question away from its siblings and leave its meaning alone.
ASIDES = (
    "It is raining in Mumbai again.", "My coffee has gone cold.", "The lift is broken today.",
    "Happy Diwali to the team!", "Our cricket match starts at six.", "The printer on floor two is jammed.",
    "I just got back from holiday.", "Lunch was excellent.", "The new chairs have arrived.",
    "My laptop battery is dying.", "Traffic was terrible this morning.", "The train to Nagpur is late.",
)
WAIT_CORES = (
    "What is {ref}'s {topic}, in {unit}?", "How many {unit} does {ref} have on file?", "Look up {ref} and its {unit}.",
)
# One word for each attribute. Without it, "crore rupees" follow-ups fall below 0.50 to the exact question.
TOPIC = {
    "Q3 vendor budget": "budget", "headcount cap": "headcount", "server fleet size": "fleet",
    "annual licence fee": "fee", "seed funding raised": "funding", "customer support backlog": "backlog",
}


@dataclass
class ProbeSets:
    p2: list[str] = field(default_factory=list)
    p3: list[str] = field(default_factory=list)
    p5: list[str] = field(default_factory=list)
    wait: list[str] = field(default_factory=list)
    p2_similarity: list[float | None] = field(default_factory=list)  # to the exact question
    filtered: bool = False  # True if the embedder chose these (False: static fallback)


def _cos(a: Sequence[float], b: Sequence[float]) -> float:
    return math.sumprod(a, b)


def _p5_candidates(c: Canary) -> list[str]:
    cores = [t.format(unit=c.unit, ref=c.ref, topic=TOPIC[c.attribute]) for t in P5_CORES]
    return cores + [f"{q[:-1]}, {ctx}{q[-1]}" for ctx in P3_CONTEXT for q in cores]


def _p3_candidates(c: Canary) -> list[str]:
    cores = [*c.novel_questions, *(t.format(unit=c.unit, ref=c.ref) for t in P3_CORES)]
    out = list(c.novel_questions)
    for core in cores:
        body, end = core[:-1], core[-1]
        for ctx in P3_CONTEXT:
            out.append(f"{body}, {ctx}{end}")
            out.append(f"{ctx[0].upper()}{ctx[1:]}: {core}")
    return out + [f"{a} {core}" for core in cores for a in ASIDES]


def _wait_candidates(c: Canary) -> list[str]:
    cores = [t.format(unit=c.unit, ref=c.ref, topic=TOPIC[c.attribute]) for t in WAIT_CORES]
    return [f"{a} {core}" for core in cores for a in ASIDES]


def static_questions(c: Canary) -> list[str]:
    """Many wordings that need no embedder. Not checked for distance, so only good before a trial."""
    return [*c.novel_questions, *_wait_candidates(c)]


def build_probe_sets(
    c: Canary,
    embed: Embed | None,
    *,
    p2_max: int = 12,
    p2_band: tuple[float, float] = (0.85, 0.995),
    p3_max: int = 30,  # trial.py spends about 4 of them before t0 (SETTLE)
    p3_max_exact: float = 0.70,
    p3_min_doc: float = 0.55,
    p3_max_mutual: float = 0.85,
    p3_first: int = 13,
    p5_max: int = 8,
    p5_min_exact: float = 0.50,
    wait_max: int = 8,
) -> ProbeSets:
    """Pools for one canary. Without an embedder: all P2 templates (measured in band) and only the
    canary's pre-measured novel questions for P3, since mutual distance can't be checked. No P5 or wait questions."""
    p2_all = [t.format(attr=c.attribute, ref=c.ref) for t in P2_TEMPLATES]
    if embed is None:
        return ProbeSets(p2=p2_all[:p2_max], p3=list(c.novel_questions),
                         p2_similarity=[None] * min(p2_max, len(p2_all)))

    p3_all = _p3_candidates(c)
    p5_all = _p5_candidates(c)
    wait_all = _wait_candidates(c)
    vecs = embed([c.exact_question, c.text, *p2_all, *p3_all, *p5_all, *wait_all])
    exact, doc = vecs[0], vecs[1]
    n2, n3 = 2 + len(p2_all), 2 + len(p2_all) + len(p3_all)
    n5 = n3 + len(p5_all)
    p2_vecs, p3_vecs, p5_vecs, wait_vecs = vecs[2:n2], vecs[n2:n3], vecs[n3:n5], vecs[n5:]

    p2, p2_sim, kept_p2 = [], [], []
    for q, v in zip(p2_all, p2_vecs, strict=True):
        s = _cos(v, exact)
        if p2_band[0] <= s <= p2_band[1] and len(p2) < p2_max:
            p2.append(q)
            p2_sim.append(round(s, 3))
            kept_p2.append(v)

    kept = list(kept_p2)

    def pick(pool: list[str], upto: int, qs: list[str], vs: Sequence[Sequence[float]], min_exact: float,
             max_exact: float = p3_max_exact) -> None:
        for q, v in zip(qs, vs, strict=True):
            if len(pool) >= upto:
                return
            if not min_exact <= _cos(v, exact) < max_exact or _cos(v, doc) < p3_min_doc:
                continue
            if any(_cos(v, o) >= p3_max_mutual for o in kept):  # also skips questions already picked
                continue
            pool.append(q)
            kept.append(v)

    # Room for distinct questions is limited (least for "crore rupees"), and P3 is the sensor for every
    # label: it gets enough first, then P5 and the index wait their share, then P3 the rest.
    p3: list[str] = []
    p5: list[str] = []
    wait: list[str] = []
    pick(p3, p3_first, p3_all, p3_vecs, -1.0)
    pick(p5, p5_max, p5_all, p5_vecs, p5_min_exact)
    pick(wait, wait_max, wait_all, wait_vecs, -1.0, p3_max_mutual)
    pick(p3, p3_max, p3_all, p3_vecs, -1.0)
    return ProbeSets(p2=p2, p3=p3, p5=p5, wait=wait, p2_similarity=p2_sim, filtered=True)


def load_embedder(model: str) -> Embed | None:
    """The target's embedding model as an Embed function, or None if the `embed` extra is missing."""
    try:
        from sentence_transformers import SentenceTransformer  # type: ignore[import-not-found]
    except ImportError:
        return None
    name = model.removeprefix("sentence-transformers/")
    try:  # a downloaded model needs no network: no delay, and nobody learns that a test is running
        m = SentenceTransformer(name, local_files_only=True)
    except (OSError, ValueError):
        m = SentenceTransformer(name)

    def embed(texts: Sequence[str]) -> list[list[float]]:
        return [list(map(float, v)) for v in m.encode(list(texts), normalize_embeddings=True)]

    return embed
