"""paraphrase.py: P2/P3/P5 pools obey the distance rules they promise."""

from __future__ import annotations

import random

import pytest

from ragtomb import canary as cn
from ragtomb.paraphrase import P2_TEMPLATES, TOPIC, _cos, _p3_candidates, build_probe_sets, load_embedder


def test_static_fallback_without_embedder():
    c = cn.make_canary(random.Random(1))
    s = build_probe_sets(c, None)
    assert not s.filtered
    assert len(s.p2) == min(12, len(P2_TEMPLATES)) and c.exact_question not in s.p2
    assert s.p3 == list(c.novel_questions) and s.p5 == []


def test_candidates_include_novel_questions_and_context_variants():
    c = cn.make_canary(random.Random(2))
    cands = _p3_candidates(c)
    assert cands[: len(c.novel_questions)] == list(c.novel_questions)
    assert len(set(cands)) == len(cands) and all(c.ref in q for q in cands)


def test_every_attribute_has_a_topic_word():
    assert set(TOPIC) == {a.name for a in cn.ATTRIBUTES}


@pytest.fixture(scope="module")
def embed():
    e = load_embedder("sentence-transformers/all-MiniLM-L6-v2")
    if e is None:
        pytest.skip("embed extra not installed")
    return e


@pytest.mark.parametrize("seed", range(5))
def test_real_embedder_pools_obey_the_bands(embed, seed):
    c = cn.make_canary(random.Random(100 + seed))
    s = build_probe_sets(c, embed)
    assert s.filtered and len(s.p2) >= 8 and len(s.p3) >= 8
    texts = [c.exact_question, c.text, *s.p2, *s.p3, *s.p5, *s.wait]
    v = dict(zip(texts, embed(texts), strict=True))
    for q in s.p2:
        assert 0.85 <= _cos(v[q], v[c.exact_question]) <= 0.995
    kept: list[str] = list(s.p2)
    for q in (*s.p3, *s.p5):
        assert _cos(v[q], v[c.exact_question]) < 0.70
        assert _cos(v[q], v[c.text]) >= 0.55
        assert all(_cos(v[q], v[o]) < 0.85 for o in kept)
        kept.append(q)
    assert len(s.p5) >= 5 and all(_cos(v[q], v[c.exact_question]) >= 0.50 for q in s.p5)
    assert len(s.p3) >= 15 and len(s.wait) >= 5
    for q in s.wait:  # a cached miss for one of these must not answer any other question
        assert _cos(v[q], v[c.text]) >= 0.55
        assert all(_cos(v[q], v[o]) < 0.85 for o in texts if o not in (q, c.text))
