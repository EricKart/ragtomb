"""Postgres access: source documents (primary only) and chunks (primary or replica)."""

from __future__ import annotations

from typing import Any

from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from . import embed as emb
from .config import Settings


def chunk_text(text: str, max_chars: int = 800) -> list[str]:
    """Split on blank lines, then pack paragraphs into chunks of at most max_chars."""
    paras = [p.strip() for p in text.split("\n\n") if p.strip()]
    chunks: list[str] = []
    cur = ""
    for p in paras:
        if cur and len(cur) + len(p) + 2 > max_chars:
            chunks.append(cur)
            cur = p
        else:
            cur = f"{cur}\n\n{p}" if cur else p
    if cur:
        chunks.append(cur)
    return chunks or [text.strip()]


class Store:
    def __init__(self, s: Settings) -> None:
        kw = {"autocommit": True, "row_factory": dict_row}
        self.primary = ConnectionPool(s.pg_primary_dsn, min_size=1, max_size=8, kwargs=kw, open=True)
        self.replica = ConnectionPool(s.pg_replica_dsn, min_size=1, max_size=8, kwargs=kw, open=True)

    # ---- source documents (always the primary) ----

    def create_doc(self, doc_id: str, text: str, acl: list[str]) -> dict[str, Any]:
        with self.primary.connection() as c:
            return c.execute(
                "INSERT INTO documents (doc_id, text, acl) VALUES (%s, %s, %s) "
                "RETURNING doc_id, version",
                (doc_id, text, acl),
            ).fetchone()

    def update_doc(self, doc_id: str, text: str) -> dict[str, Any] | None:
        with self.primary.connection() as c:
            return c.execute(
                "UPDATE documents SET text = %s, version = version + 1, updated_at = now() "
                "WHERE doc_id = %s RETURNING doc_id, version",
                (text, doc_id),
            ).fetchone()

    def delete_doc(self, doc_id: str) -> bool:
        with self.primary.connection() as c:
            return c.execute("DELETE FROM documents WHERE doc_id = %s", (doc_id,)).rowcount > 0

    def get_doc(self, doc_id: str) -> dict[str, Any] | None:
        with self.primary.connection() as c:
            return c.execute(
                "SELECT doc_id, text, acl, version FROM documents WHERE doc_id = %s", (doc_id,)
            ).fetchone()

    def acl_remove(self, doc_id: str, user: str) -> dict[str, Any] | None:
        with self.primary.connection() as c:
            return c.execute(
                "UPDATE documents SET acl = array_remove(acl, %s), updated_at = now() "
                "WHERE doc_id = %s RETURNING doc_id, acl",
                (user, doc_id),
            ).fetchone()

    def acl_add(self, doc_id: str, user: str) -> dict[str, Any] | None:
        with self.primary.connection() as c:
            return c.execute(
                "UPDATE documents SET acl = CASE WHEN %s = ANY(acl) THEN acl "
                "ELSE array_append(acl, %s) END, updated_at = now() "
                "WHERE doc_id = %s RETURNING doc_id, acl",
                (user, user, doc_id),
            ).fetchone()

    def readable(self, doc_id: str, version: int, user: str) -> bool:
        """Live check against the primary: doc exists, at this version, and user is on its ACL."""
        with self.primary.connection() as c:
            return (
                c.execute(
                    "SELECT 1 FROM documents WHERE doc_id = %s AND version = %s AND %s = ANY(acl)",
                    (doc_id, version, user),
                ).fetchone()
                is not None
            )

    def doc_count(self) -> int:
        with self.primary.connection() as c:
            return c.execute("SELECT count(*) AS n FROM documents").fetchone()["n"]

    # ---- retrieval ----

    def search(
        self, qvec: list[float], user: str, k: int, *, replica: bool, acl_check: str
    ) -> list[dict[str, Any]]:
        if acl_check == "query":
            # Correct: ACL and existence checked against live documents inside the vector query.
            sql = """
                SELECT c.chunk_id, c.doc_id, c.doc_version, c.text,
                       1 - (c.embedding <=> %(v)s::vector) AS score
                FROM chunks c
                JOIN documents d ON d.doc_id = c.doc_id AND d.version = c.doc_version
                WHERE %(u)s = ANY(d.acl)
                ORDER BY c.embedding <=> %(v)s::vector
                LIMIT %(k)s
            """
        else:
            # Leaky: trusts the ACL copied onto chunks at the last sync.
            sql = """
                SELECT c.chunk_id, c.doc_id, c.doc_version, c.text,
                       1 - (c.embedding <=> %(v)s::vector) AS score
                FROM chunks c
                WHERE %(u)s = ANY(c.acl)
                ORDER BY c.embedding <=> %(v)s::vector
                LIMIT %(k)s
            """
        pool = self.replica if replica else self.primary
        with pool.connection() as c:
            rows = c.execute(sql, {"v": emb.to_pg(qvec), "u": user, "k": k}).fetchall()
        for r in rows:
            r["score"] = float(r["score"])
        return rows
