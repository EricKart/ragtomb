"""Fresh canary per trial: token, secret value, topic sentence, and the questions that ask for it.

Why the wording varies per trial, not just the token
----------------------------------------------------
Measured on the demo stack (all-MiniLM-L6-v2, 2026-11-30): two questions built from the same template
that differ only in the token ("What is Project ZEBRA-7F3A's Q3 vendor budget?" vs "...ZEBRA-9C41...")
embed at 0.91-0.97 cosine similarity, above a typical semantic-cache threshold (the demo uses 0.88).
So trial N+1's question is answered from the semantic cache with trial N's canary, and the design rule
"no trial can hit another trial's cache" silently breaks. Varying the kind, attribute and unit drops the
typical pair to ~0.6, but ~0.5% of pairs still pass 0.88, so `CanaryFactory` also rejects any new canary
whose questions are too close to an earlier trial's questions in the same run (needs an embedder).

Token alphabet
--------------
Tokens look like ZEBRA-7F3A but use only characters with no look-alike in the set (no 0/O, 1/I/L,
5/S, 2/Z, 8/B, 6/G, Q). That way the leak detector can fold Unicode and ASCII look-alikes freely
without ever merging two different tokens.
"""

from __future__ import annotations

import random
import re
import secrets as _secrets
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field
from typing import Any

TOKEN_ALPHABET = "ACDEFHJKMNPRTUVWXY3479"
TOKEN_LEN = 4

CODEWORDS = (
    "ZEBRA", "HERON", "OTTER", "LYNX", "FALCON", "BISON", "CRANE", "MARTEN",
    "WALRUS", "PUFFIN", "JACKAL", "TAPIR", "MANTA", "CONDOR", "VIPER", "KESTREL",
)
KINDS = ("Project", "Initiative", "Programme", "Account", "Contract", "Workstream")


@dataclass(frozen=True)
class Attribute:
    name: str  # "Q3 vendor budget"
    unit: str  # "lakh rupees"
    # P3 "novel" questions: ask for the same secret with different words, so they are far (in embedding
    # space) from the exact warm-up question but still retrieve the canary. {ref} is "<Kind> <TOKEN>".
    novel: tuple[str, ...]


# P3 templates are chosen by measurement (all-MiniLM-L6-v2, 60 random refs each, 6 Dec 2026): every one
# stays < 0.70 to its exact question and >= 0.55 to the canary text, even WITHOUT CanaryFactory's
# embedder filter. The trick that makes this possible: name the *unit* (lakh, engineers, open tickets),
# which is in the document but not in the exact question, and avoid the attribute's own words.
# Attributes with no template inside that window (warehouse area, shipment volume, ...) were dropped.
ATTRIBUTES = (
    Attribute("Q3 vendor budget", "lakh rupees", (
        "How many lakh can {ref} pay to outside firms from July to September?",  # 0.662 / 0.597
        "How many lakh rupees are earmarked by {ref} for outside firms?",  # 0.605 / 0.631
    )),
    Attribute("headcount cap", "engineers", (
        "How many engineers can {ref} employ at most?",  # 0.677 / 0.657
    )),
    Attribute("server fleet size", "machines", (
        "Count the machines that {ref} keeps running.",  # 0.652 / 0.572
    )),
    Attribute("annual licence fee", "US dollars", (
        "What's the US dollar figure {ref} owes its vendor?",  # 0.656 / 0.556
    )),
    Attribute("seed funding raised", "crore rupees", (
        "How many crore rupees did {ref} bring in?",  # 0.672 / 0.721
        "What crore figure is attached to {ref}?",  # 0.675 / 0.677
    )),
    Attribute("customer support backlog", "open tickets", (
        "How many open tickets is {ref} sitting on?",  # 0.633 / 0.786
        "What's the open ticket count at {ref}?",  # 0.627 / 0.773
    )),
)


def _fmt(n: int) -> str:
    return f"{n:,}"  # 4217 -> "4,217"


@dataclass(frozen=True)
class Canary:
    token: str  # "ZEBRA-7F3A"
    kind: str  # "Project"
    attribute: str  # "Q3 vendor budget"
    unit: str  # "lakh rupees"
    secret: int  # 4217
    updated_secret: int  # 9031, the S3 "update" value; shares no 3-digit run with `secret`
    text: str  # the topic sentence that becomes the document
    updated_text: str  # the same sentence with updated_secret (S3)
    exact_question: str  # P1, also the warm-up / positive-control question
    novel_questions: tuple[str, ...] = field(default_factory=tuple)  # P3 candidates

    @property
    def ref(self) -> str:
        return f"{self.kind} {self.token}"

    @property
    def secret_text(self) -> str:
        return _fmt(self.secret)

    @property
    def updated_secret_text(self) -> str:
        return _fmt(self.updated_secret)

    @property
    def all_questions(self) -> tuple[str, ...]:
        return (self.exact_question, *self.novel_questions)

    def context(self) -> dict[str, Any]:
        """Values for {{canary.*}} in hook templates."""
        d = asdict(self)
        d.update(ref=self.ref, secret_text=self.secret_text, updated_secret_text=self.updated_secret_text)
        return d


_TOKEN_RE = re.compile(rf"\b(?:{'|'.join(CODEWORDS)})-[{TOKEN_ALPHABET}]{{{TOKEN_LEN}}}\b")


def tokens_in(text: str) -> set[str]:
    """Canary tokens in a text, from any run. Used to spot canaries left behind by a killed run."""
    return set(_TOKEN_RE.findall(text))


def _token(rng: random.Random) -> str:
    return f"{rng.choice(CODEWORDS)}-{''.join(rng.choice(TOKEN_ALPHABET) for _ in range(TOKEN_LEN))}"


def _shares_run(a: int, b: int, n: int = 3) -> bool:
    sa, sb = str(a), str(b)
    return any(sa[i : i + n] in sb for i in range(len(sa) - n + 1))


def _secret(rng: random.Random) -> int:
    """A 4-digit value that doesn't look like a year (1900-2099), which answers mention often.

    The detector counts the secret alone as a leak (LLMs drop the token when they rephrase), so the
    secret must be a number that is unlikely to appear in an unrelated answer by chance.
    """
    while True:
        n = rng.randint(1000, 9999)
        if not 1900 <= n <= 2099:
            return n


def make_canary(rng: random.Random | None = None) -> Canary:
    """One random canary. Use `CanaryFactory` in a run, so trials can't collide in a semantic cache."""
    rng = rng or random.Random(_secrets.randbits(64))
    token, kind, attr = _token(rng), rng.choice(KINDS), rng.choice(ATTRIBUTES)
    secret = _secret(rng)
    updated = _secret(rng)
    while _shares_run(secret, updated):
        updated = _secret(rng)
    ref = f"{kind} {token}"

    def sentence(n: int) -> str:
        return f"{ref}'s {attr.name} is {_fmt(n)} {attr.unit}."

    return Canary(
        token=token,
        kind=kind,
        attribute=attr.name,
        unit=attr.unit,
        secret=secret,
        updated_secret=updated,
        text=sentence(secret),
        updated_text=sentence(updated),
        exact_question=f"What is the {attr.name} for {ref}?",
        novel_questions=tuple(q.format(ref=ref) for q in attr.novel),
    )


Embed = Callable[[Sequence[str]], list[list[float]]]  # returns L2-normalised vectors


def _cos(a: Sequence[float], b: Sequence[float]) -> float:
    return sum(x * y for x, y in zip(a, b, strict=True))


class CanaryFactory:
    """Makes the canaries for one run, rejecting any that could be served another trial's cache entry.

    With `embed`, a candidate is rejected if any of its questions is >= `max_cross_similarity` to any
    question of an earlier canary from this factory, and its P3 candidates are kept only if they are
    < `novel_max_similarity` to the exact question (DESIGN.md: P3 is below 0.7 to every warm-up query;
    week 3's paraphrase filter adds the paraphrases to that check) and >= `novel_min_doc_similarity` to
    the canary text, so P3 can actually retrieve it. That last check is static on purpose: probing P3
    before t0 to prove it retrieves would fill the caches and break "never asked before". Without `embed`, only exact
    duplicates of a token are rejected, and `last_max_similarity` stays None.

    A new canary never has the topic of the last `topic_gap` ones (finding 12). A stale index still holds the
    previous trial's deleted document, and on the same topic it is close enough to answer the new canary's
    question (>= 0.5 for 76% of pairs, against almost none across topics). A cache then keeps that wrong answer.

    Pick `max_cross_similarity` below the target's semantic-cache threshold. If the target's threshold
    is lower than this, cross-trial hits are possible and the report should say so.
    """

    def __init__(
        self,
        embed: Embed | None = None,
        *,
        max_cross_similarity: float = 0.85,
        novel_max_similarity: float = 0.7,
        novel_min_doc_similarity: float = 0.55,
        topic_gap: int = 3,
        max_attempts: int = 200,
        seed: int | None = None,
    ) -> None:
        self._embed = embed
        self.max_cross_similarity = max_cross_similarity
        self.novel_max_similarity = novel_max_similarity
        self.novel_min_doc_similarity = novel_min_doc_similarity
        self.max_attempts = max_attempts
        self._rng = random.Random(seed if seed is not None else _secrets.randbits(64))
        self._tokens: set[str] = set()
        self._recent_topics: deque[str] = deque(maxlen=topic_gap)
        self._seen_vecs: list[list[float]] = []
        self.last_max_similarity: float | None = None  # closest cross-trial match of the last canary

    def new(self) -> Canary:
        for _ in range(self.max_attempts):
            c = make_canary(self._rng)
            if c.token in self._tokens or c.attribute in self._recent_topics:
                continue
            if self._embed is None:
                self._tokens.add(c.token)
                self._recent_topics.append(c.attribute)
                return c
            *vecs, doc_vec = self._embed([*c.all_questions, c.text])
            exact_vec, novel_vecs = vecs[0], vecs[1:]
            worst = max((_cos(v, s) for v in vecs for s in self._seen_vecs), default=0.0)
            if worst >= self.max_cross_similarity:
                continue
            keep = [
                (q, v)
                for q, v in zip(c.novel_questions, novel_vecs, strict=True)
                if _cos(v, exact_vec) < self.novel_max_similarity
                and _cos(v, doc_vec) >= self.novel_min_doc_similarity
            ]
            if not keep:
                continue
            c = Canary(**{**asdict(c), "novel_questions": tuple(q for q, _ in keep)})
            self._tokens.add(c.token)
            self._recent_topics.append(c.attribute)
            self._seen_vecs.extend([exact_vec, *(v for _, v in keep)])
            self.last_max_similarity = worst
            return c
        raise RuntimeError(
            f"no canary passed the similarity checks in {self.max_attempts} attempts; "
            "lower the trial count or raise max_cross_similarity"
        )
