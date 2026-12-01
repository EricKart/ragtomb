"""Append-only results/<run-id>/events.jsonl, one line per probe or hook call (or state change).

The event log is the source of truth; every report is rebuilt from it, so a run can be re-analysed
without probing again. Rules:
  * Append only. Nothing is ever rewritten, so a crash leaves every line written before it intact.
  * Every line has both clocks: `mono_ns` (time.monotonic_ns, for durations) and `wall` (UTC ISO time,
    for humans and logs only). Never subtract wall times.
  * Each line is flushed as it is written, so `tail -f events.jsonl` works during a run.
  * Secrets never go in here: log identity *names*, never their headers.
"""

from __future__ import annotations

import json
import secrets
import threading
import time
from collections.abc import Iterator
from dataclasses import asdict, is_dataclass
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path
from typing import Any, Self, TextIO

SCHEMA_VERSION = 1


def new_run_id(now: datetime | None = None) -> str:
    """Sortable and unique: 20261130T101502Z-3fa9."""
    now = now or datetime.now(UTC)
    return f"{now.strftime('%Y%m%dT%H%M%SZ')}-{secrets.token_hex(2)}"


def _default(o: Any) -> Any:
    if is_dataclass(o) and not isinstance(o, type):
        return asdict(o)
    if isinstance(o, Enum):
        return o.value
    if isinstance(o, (set, frozenset, tuple)):
        return list(o)
    if isinstance(o, Path):
        return str(o)
    raise TypeError(f"not JSON-serialisable: {type(o).__name__}")


class EventLog:
    """Thread-safe JSONL appender. Use as a context manager, or call close()."""

    def __init__(self, path: str | Path, run_id: str) -> None:
        self.path = Path(path)
        self.run_id = run_id
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._f: TextIO = self.path.open("a", encoding="utf-8")
        self._lock = threading.Lock()

    @classmethod
    def for_run(cls, results_dir: str | Path = "results", run_id: str | None = None) -> EventLog:
        run_id = run_id or new_run_id()
        return cls(Path(results_dir) / run_id / "events.jsonl", run_id)

    def write(self, kind: str, *, mono_ns: int | None = None, **fields: Any) -> dict[str, Any]:
        """Append one event. `mono_ns` defaults to now; pass the real send time for probes."""
        ev = {
            "v": SCHEMA_VERSION,
            "run_id": self.run_id,
            "kind": kind,
            "mono_ns": time.monotonic_ns() if mono_ns is None else mono_ns,
            "wall": datetime.now(UTC).isoformat(timespec="milliseconds"),
            **fields,
        }
        line = json.dumps(ev, default=_default, ensure_ascii=False, separators=(",", ":"))
        with self._lock:
            self._f.write(line + "\n")
            self._f.flush()
        return ev

    def close(self) -> None:
        with self._lock:
            if not self._f.closed:
                self._f.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def read_events(path: str | Path, *, kind: str | None = None) -> Iterator[dict[str, Any]]:
    """Yield events in file order. A torn last line (the run crashed mid-write) is skipped."""
    with Path(path).open(encoding="utf-8") as f:
        lines = f.readlines()
    for i, line in enumerate(lines):
        line = line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            if i == len(lines) - 1:
                return  # only the final line may be torn
            raise
        if kind is None or ev.get("kind") == kind:
            yield ev
