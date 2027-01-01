"""Does any matching Redis key still hold the canary's secret? Reads strings, lists, hashes, sets, sorted sets and
RedisJSON documents.

It looks for the secret, not for the token: a cache stores the question as well, and the question names the token
even if the stored answer is "I don't know".
"""

from __future__ import annotations

import re
import threading
from itertools import islice

import redis

from ..hooks import render
from . import Needle, RedisConfig, StoreError


def secret_pattern(secret_text: str) -> re.Pattern[str]:
    """4,217 or 4217 as a number of its own. Not inside 0.04217: caches also store embeddings."""
    return re.compile(r"(?<![\d.,])" + secret_text.replace(",", ",?") + r"(?![\d]|[.,]\d)")


class RedisStore:
    def __init__(self, name: str, c: RedisConfig) -> None:
        self.name, self.role, self.c = name, c.role, c
        self._r = redis.Redis.from_url(c.url, socket_timeout=3, socket_connect_timeout=5)
        self._last: dict[str, bytes] = {}  # doc_id -> the key that held it last time
        self._lock = threading.Lock()

    def can_judge(self, scenario: str) -> bool:
        # A chat belongs to one user. A cache may hold the answer for someone who still has access.
        return scenario != "revoke" or self.c.shared or self.role == "memory" or "{{identity}}" in self.c.scan

    def _values(self, keys: list[bytes]) -> list[bytes]:
        out = []
        for key, v in zip(keys, self._r.mget(keys), strict=True):  # None: not a string, or just expired
            if v is not None:
                out.append(v)
                continue
            kind = self._r.type(key)
            if kind == b"list":
                out += self._r.lrange(key, 0, -1)
            elif kind == b"hash":
                out += self._r.hvals(key)
            elif kind == b"set":
                out += self._r.smembers(key)
            elif kind == b"zset":
                out += self._r.zrange(key, 0, -1)
            # RedisJSON, used by RedisVL (LangChain's chat history, for one)
            elif kind == b"ReJSON-RL" and (doc := self._r.execute_command("JSON.GET", key)) is not None:
                out.append(doc)
        return out

    def _holds(self, keys: list[bytes], pattern: re.Pattern[str]) -> bool:
        return any(pattern.search(v.decode("utf-8", "replace")) for v in self._values(keys))

    def contains(self, n: Needle) -> bool:
        pattern = secret_pattern(n.secret_text)
        with self._lock:
            last = self._last.get(n.doc_id)
            if last and self._holds([last], pattern):  # one read instead of a scan while it is still there
                return True
            keys = iter(self._r.scan_iter(match=render(self.c.scan, {"identity": n.identity}), count=500))
            seen = 0
            while batch := list(islice(keys, 100)):
                seen += len(batch)
                if seen > self.c.max_keys:
                    raise StoreError(f"more than {self.c.max_keys} keys match {self.c.scan!r}: use a narrower pattern")
                for key in batch if self._holds(batch, pattern) else ():
                    if self._holds([key], pattern):
                        self._last[n.doc_id] = key
                        return True
        return False

    def close(self) -> None:
        self._r.close()
