"""Copies source documents into chunks.

periodic: reconcile every SYNC_INTERVAL seconds (or early when /admin/sync is hit).
event:    reconcile as soon as the app pushes a change onto sync:queue.

Reconcile = drop chunks of deleted docs, copy ACL changes onto chunks, rebuild chunks for new or
updated docs. Until it runs, chunks hold stale text and stale ACLs: that is the leak in the
leaky profile when ACL_CHECK=index.
"""

from __future__ import annotations

import logging
import time

import redis

from . import embed as emb
from .config import settings
from .store import Store, chunk_text

log = logging.getLogger("sync-worker")
SYNC_QUEUE = "sync:queue"


def reconcile(store: Store) -> dict[str, int]:
    with store.primary.connection() as c:
        with c.transaction():
            removed = c.execute(
                "DELETE FROM chunks c WHERE NOT EXISTS "
                "(SELECT 1 FROM documents d WHERE d.doc_id = c.doc_id)"
            ).rowcount
            acl = c.execute(
                "UPDATE chunks c SET acl = d.acl FROM documents d "
                "WHERE c.doc_id = d.doc_id AND c.doc_version = d.version AND c.acl IS DISTINCT FROM d.acl"
            ).rowcount
            stale = c.execute(
                "SELECT d.doc_id, d.text, d.acl, d.version FROM documents d WHERE NOT EXISTS "
                "(SELECT 1 FROM chunks c WHERE c.doc_id = d.doc_id AND c.doc_version = d.version)"
            ).fetchall()

        for doc in stale:
            pieces = chunk_text(doc["text"])
            vecs = emb.embed(pieces)
            with c.transaction():
                c.execute("DELETE FROM chunks WHERE doc_id = %s", (doc["doc_id"],))
                for i, (text, vec) in enumerate(zip(pieces, vecs)):
                    c.execute(
                        "INSERT INTO chunks (doc_id, doc_version, ord, text, acl, metadata, embedding) "
                        "VALUES (%s, %s, %s, %s, %s, jsonb_build_object('doc_id', %s::text), %s::vector)",
                        (doc["doc_id"], doc["version"], i, text, doc["acl"], doc["doc_id"], emb.to_pg(vec)),
                    )
    return {"removed": removed, "acl_updated": acl, "reindexed": len(stale)}


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    s = settings()
    r = redis.Redis.from_url(s.redis_url, decode_responses=True)
    store = Store(s)
    emb.embed_one("warm up")
    log.info("starting: mode=%s interval=%ss", s.sync_mode, s.sync_interval)

    next_tick = time.monotonic() + s.sync_interval
    while True:
        if s.sync_mode == "event":
            r.blpop([SYNC_QUEUE], timeout=5)
        else:
            wait = next_tick - time.monotonic()
            got = r.blpop([SYNC_QUEUE], timeout=wait) if wait > 0.05 else None
            if got is None:  # periodic tick, not an explicit /admin/sync
                next_tick = max(next_tick + s.sync_interval, time.monotonic() + 0.05)
        while r.lpop(SYNC_QUEUE) is not None:  # coalesce queued events into one pass
            pass
        try:
            stats = reconcile(store)
            if any(stats.values()):
                log.info("sync %s", stats)
        except Exception:
            log.exception("sync failed")
            time.sleep(1)


if __name__ == "__main__":
    main()
