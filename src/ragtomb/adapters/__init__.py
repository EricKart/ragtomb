"""White-box adapters (pgvector, qdrant, redis), each with contains(canary) -> bool.
They confirm which layer leaked; they never decide whether a probe is a leak. Week 4."""
