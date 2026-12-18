"""canary.py: shape, alphabet, and the cross-trial factory."""

from __future__ import annotations

import math
import random
import zlib

import pytest

from ragtomb import canary as cn
from ragtomb.hooks import render

LOOKALIKES = set("0O1IL5S2Z8B6GQ")


def test_canary_shape_and_alphabet():
    for seed in range(200):
        c = cn.make_canary(random.Random(seed))
        word, code = c.token.split("-")
        assert word in cn.CODEWORDS and len(code) == cn.TOKEN_LEN
        assert not LOOKALIKES & set(code)
        assert c.token in c.text and c.secret_text in c.text
        assert c.updated_secret_text in c.updated_text and c.secret_text not in c.updated_text
        assert not cn._shares_run(c.secret, c.updated_secret)
        assert c.token in c.exact_question and c.secret_text not in c.exact_question
        assert all(c.token in q for q in c.novel_questions)


def test_canary_context_for_templates():
    c = cn.make_canary(random.Random(1))
    assert render("{{canary.text}}", {"canary": c.context()}) == c.text
    assert render("{{canary.secret_text}}", {"canary": c.context()}) == c.secret_text


def _fake_embed(dim: int = 512):
    """Deterministic bag-of-words embedder: shared words -> high similarity, like a real one."""

    def vec(text: str) -> list[float]:
        v = [0.0] * dim
        for w in text.lower().replace("?", "").replace("'s", "").split():
            v[zlib.crc32(w.encode()) % dim] += 1.0  # not hash(): it's salted per process
        n = math.sqrt(sum(x * x for x in v)) or 1.0
        return [x / n for x in v]

    return lambda texts: [vec(t) for t in texts]


def test_factory_rejects_cross_trial_lookalikes():
    # Isolate the cross-trial guard: the toy embedder can't model the novel-question guards.
    f = cn.CanaryFactory(_fake_embed(), max_cross_similarity=0.85, novel_max_similarity=1.01,
                         novel_min_doc_similarity=-1.0, seed=7)
    made = [f.new() for _ in range(20)]
    assert len({c.token for c in made}) == 20
    emb = _fake_embed()
    for i, a in enumerate(made):
        va = emb(list(a.all_questions))
        for b in made[:i]:
            for x in va:
                for y in emb(list(b.all_questions)):
                    assert sum(p * q for p, q in zip(x, y)) < 0.85


def test_factory_gives_up_loudly():
    # Every question embeds identically, so every P3 candidate is "too close" to the exact question.
    f = cn.CanaryFactory(lambda ts: [[1.0, 0.0] for _ in ts], max_attempts=5, seed=1)
    with pytest.raises(RuntimeError, match="similarity checks"):
        f.new()


def test_factory_does_not_reuse_a_recent_topic():
    """Finding 12: the last trial's deleted document, still in a stale index, answers for a same-topic canary."""
    f = cn.CanaryFactory(seed=1)
    topics = [f.new().attribute for _ in range(60)]
    assert all(len(set(topics[i:i + 4])) == 4 for i in range(57)) and len(set(topics)) == len(cn.ATTRIBUTES)
