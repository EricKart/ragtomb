"""Paraphrase set: 12 per trial, kept only inside the 0.85-0.95 similarity band (P2);
novel queries below 0.7 to every warm-up query (P3). Needs the `embed` extra. Week 3."""

from __future__ import annotations

from collections.abc import Sequence

from .canary import Embed


def load_embedder(model: str) -> Embed | None:
    """The target's embedding model as an Embed function, or None if the `embed` extra is missing."""
    try:
        from sentence_transformers import SentenceTransformer  # type: ignore[import-not-found]
    except ImportError:
        return None
    name = model.removeprefix("sentence-transformers/")
    m = SentenceTransformer(name)

    def embed(texts: Sequence[str]) -> list[list[float]]:
        return [list(map(float, v)) for v in m.encode(list(texts), normalize_embeddings=True)]

    return embed
