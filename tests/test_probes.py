"""probes.py: answers and sources extracted; every non-answer is an error."""

from __future__ import annotations

import json

import anyio
import httpx
import pytest

from ragtomb.config import Config
from ragtomb.probes import ProbeClass, ProbeClient


def _client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


CFG = Config.model_validate({
    "identities": {"alice": {"headers": {"Authorization": "Bearer alice"}}, "bob": {}},
    "ask": {"url": "http://t/ask", "body": {"question": "{{question}}", "session_id": "{{session_id}}"},
            "answer_path": "$.answer", "sources_path": "$.sources[*].doc_id", "timeout": "2s"},
    "source": {"create": {"http": {"url": "http://t/docs"}}, "delete": {"http": {"url": "http://t/d"}}},
})


def _probe(handler, **kw):
    async def go():
        async with _client(handler) as c:
            return await ProbeClient(CFG, c, **kw).ask("alice", "q?", ProbeClass.P1)

    return anyio.run(go)


def test_probe_ok_extracts_answer_and_sources():
    def handler(req):
        assert req.headers["authorization"] == "Bearer alice"
        assert json.loads(req.content) == {"question": "q?", "session_id": None}
        return httpx.Response(200, json={"answer": "A", "sources": [{"doc_id": "d1"}, {"doc_id": "d2"}]},
                              headers={"X-Served-By": "exact_cache"})

    r = _probe(handler)
    assert r.ok and r.answer == "A" and r.sources == ["d1", "d2"] and r.probe_class == "P1"
    assert r.served_by is None  # ground truth is not read unless a test asks for it
    assert _probe(handler, record_ground_truth=True).served_by == "exact_cache"


@pytest.mark.parametrize(
    "response, err",
    [
        (httpx.Response(500, text="x"), "HTTP 500"),
        (httpx.Response(403, json={"answer": "secret"}), "HTTP 403"),
        (httpx.Response(200, text="<html>"), "not JSON"),
        (httpx.Response(200, json={"text": "A"}), "matched nothing"),
        (httpx.Response(200, json={"answer": None}), "matched nothing"),
    ],
)
def test_probe_errors_are_never_clean(response, err):
    r = _probe(lambda req: response)
    assert not r.ok and err in r.error and r.answer is None


def test_probe_transport_error():
    def handler(req):
        raise httpx.ConnectError("refused")

    r = _probe(handler)
    assert not r.ok and "ConnectError" in r.error


def test_idle_connections_are_dropped_before_the_server_drops_them():
    """A probe must not go out on a connection the server is closing: that fails, and ERROR inflates TTC."""
    import threading
    import time
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from ragtomb.probes import http_client

    ports = []

    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"  # keep-alive

        def do_GET(self):
            ports.append(self.client_address[1])
            self.send_response(200)
            self.send_header("content-length", "0")
            self.end_headers()

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    async def go():
        async with http_client() as c:
            url = f"http://127.0.0.1:{srv.server_port}/"
            await c.get(url)
            await c.get(url)  # at once: the connection is reused
            time.sleep(2.2)  # noqa: ASYNC251  (nothing else runs)
            await c.get(url)  # idle for longer than 2 s: a new one

    anyio.run(go)
    srv.shutdown()
    assert ports[0] == ports[1] != ports[2]
