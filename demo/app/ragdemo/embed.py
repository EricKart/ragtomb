"""Embeddings with fastembed (ONNX, CPU only).

Same weights as sentence-transformers/all-MiniLM-L6-v2, without pulling torch into the image.
Vectors are L2-normalised, so cosine similarity is a dot product.
"""

from __future__ import annotations

import os
from functools import lru_cache

import numpy as np
from fastembed import TextEmbedding

MODEL = os.environ.get("EMBED_MODEL", "sentence-transformers/all-MiniLM-L6-v2")
DIM = 384


@lru_cache(maxsize=1)
def _model() -> TextEmbedding:
    return TextEmbedding(MODEL, cache_dir=os.environ.get("FASTEMBED_CACHE_PATH"))


def embed(texts: list[str]) -> list[list[float]]:
    out = []
    for v in _model().embed(texts):
        v = np.asarray(v, dtype=np.float32)
        n = float(np.linalg.norm(v)) or 1.0
        out.append((v / n).tolist())
    return out


def embed_one(text: str) -> list[float]:
    return embed([text])[0]


def cosine(a: list[float], b: list[float]) -> float:
    return float(np.dot(np.asarray(a, dtype=np.float32), np.asarray(b, dtype=np.float32)))


def to_pg(v: list[float]) -> str:
    return "[" + ",".join(f"{x:.6f}" for x in v) + "]"
