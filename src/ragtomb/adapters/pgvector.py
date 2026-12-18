"""Is the canary's row still in a Postgres table? Works for a primary and for a read replica."""

from __future__ import annotations

import threading

import psycopg

from . import Needle, PgvectorConfig


class PgvectorStore:
    def __init__(self, name: str, c: PgvectorConfig) -> None:
        self.name, self.role, self.c = name, c.role, c
        self._conn: psycopg.Connection | None = None
        self._lock = threading.Lock()

    def can_judge(self, scenario: str) -> bool:
        return {"update": self.c.text, "revoke": self.c.readable}.get(scenario, True) is not None

    def sql(self, scenario: str) -> str:
        where = [f"({self.c.match})"]
        if self.c.readable and scenario == "revoke":
            where.append(f"({self.c.readable})")
        if self.c.text and scenario == "update":
            where.append(f"position(%(secret)s in {self.c.text}) > 0")
        return f"SELECT EXISTS (SELECT 1 FROM {self.c.table} WHERE {' AND '.join(where)})"

    def contains(self, n: Needle) -> bool:
        with self._lock:
            if self._conn is None or self._conn.closed:
                self._conn = psycopg.connect(self.c.dsn, autocommit=True, connect_timeout=5)
                # A mistake in `match` must not be able to change or block somebody's database.
                self._conn.execute("SET default_transaction_read_only = on")
                self._conn.execute("SET statement_timeout = '3s'")
            row = self._conn.execute(self.sql(n.scenario), {
                "doc_id": n.doc_id, "identity": n.identity, "secret": n.secret_text}).fetchone()
        return bool(row and row[0])

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
