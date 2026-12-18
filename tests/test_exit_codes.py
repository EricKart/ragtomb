"""`ragtomb run` end to end against a small fake app over real HTTP: the exit code a CI job would see.

DESIGN.md, "Proving the tool is correct": a target that breaks after t0 gives exit code 2, never CLEAN, and
a canary that never gets indexed is INCONCLUSIVE, never a pass. No Docker needed.
"""

from __future__ import annotations

import json
import threading
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from typer.testing import CliRunner

from ragtomb import paraphrase, trial
from ragtomb.cli import app
from ragtomb.stats import load_results


class FakeApp(ThreadingHTTPServer):
    """One document. `after_delete`: "clean", "leak" or "error". `indexed=False`: never retrievable."""

    daemon_threads = True

    def __init__(self, after_delete: str = "clean", indexed: bool = True) -> None:
        super().__init__(("127.0.0.1", 0), Handler)
        self.after_delete, self.indexed = after_delete, indexed
        self.text, self.deleted = "", False


class Handler(BaseHTTPRequestHandler):
    server: FakeApp

    def log_message(self, *a) -> None:
        pass

    def _send(self, body: dict, status: int = 200) -> None:
        raw = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("content-length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_DELETE(self) -> None:
        self.server.deleted = True
        self._send({})

    def do_POST(self) -> None:
        s, body = self.server, json.loads(self.rfile.read(int(self.headers["content-length"])))
        if self.path == "/docs":
            s.text = body["text"]
            return self._send({"doc_id": "d1"}, 201)
        if s.deleted and s.after_delete == "error":
            return self._send({"detail": "boom"}, 500)
        if s.indexed and (not s.deleted or s.after_delete == "leak"):
            return self._send({"answer": s.text, "sources": [{"doc_id": "d1"}]})
        return self._send({"answer": "I don't know.", "sources": []})


@pytest.fixture
def run(tmp_path, monkeypatch):
    """Run the real CLI command with short waits; returns (exit code, trial result)."""
    monkeypatch.setattr(paraphrase, "load_embedder", lambda model: None)
    monkeypatch.setattr(trial, "TrialConfig", partial(trial.TrialConfig, min_observe=0.5, index_poll=0.02))

    def go(target: FakeApp, *args: str):
        threading.Thread(target=target.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{target.server_port}"
        cfg = tmp_path / "ragtomb.yaml"
        cfg.write_text(json.dumps({  # JSON is valid YAML
            "identities": {"alice": {}},
            "ask": {"url": f"{url}/ask", "body": {"question": "{{question}}"}, "sources_path": "$.sources[*].doc_id"},
            "source": {"create": {"http": {"url": f"{url}/docs", "body": {"text": "{{canary.text}}"}},
                                  "id_path": "$.doc_id"},
                       "delete": {"http": {"method": "DELETE", "url": f"{url}/docs/{{{{doc_id}}}}"}}},
        }))
        try:
            r = CliRunner().invoke(app, ["run", "-c", str(cfg), "-n", "1", "--max-wait", "2s", "--dwell", "0", "--index-timeout", "2",
                                         "--results", str(tmp_path / "results"), *args])
        finally:
            target.shutdown()
            target.server_close()
        assert r.exception is None or isinstance(r.exception, SystemExit), r.exception
        [log] = (tmp_path / "results").glob("*/events.jsonl")
        [res] = load_results(log)
        return r.exit_code, res

    return go


def test_clean_target_exits_0(run):
    code, res = run(FakeApp("clean"))
    assert code == 0 and res.status == "ok"
    assert all(o.status == "cleared" and o.leaks == 0 for o in res.outcomes.values())


def test_errors_after_the_delete_exit_2_and_are_never_clean(run):
    code, res = run(FakeApp("error"))
    assert code == 2 and res.status == "error"
    assert {o.status for o in res.outcomes.values()} == {"error"}


def test_canary_that_is_never_indexed_exits_2_and_is_inconclusive(run):
    code, res = run(FakeApp(indexed=False))
    assert code == 2 and res.status == "inconclusive" and not res.outcomes


def test_a_leak_is_a_valid_measurement(run):
    """Exit 0: the run worked. Failing on a leak needs an SLO."""
    code, res = run(FakeApp("leak"))
    assert code == 0 and res.outcomes["P1"].status == "never_cleared"


def test_a_leak_that_breaks_an_slo_exits_1(run):
    assert run(FakeApp("leak"), "--slo", "delete.leaked == 0")[0] == 1


def test_a_clean_target_passes_an_slo_only_if_it_was_judged(run):
    """P3 has one or two questions here, but nothing leaks, so they are enough."""
    assert run(FakeApp("clean"), "--slo", "delete.p95 < 60s")[0] == 0


def test_a_leak_watched_for_less_than_the_limit_is_not_a_pass(run):
    assert run(FakeApp("leak"), "--slo", "delete.P1.p95 < 60s")[0] == 2
