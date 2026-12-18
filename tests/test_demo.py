"""demo.py without Docker: the pieces that could hurt a user's machine or quietly test the wrong thing."""

from __future__ import annotations

import re
import time

import anyio
import httpx
import pytest
import yaml
from test_layers import CFG, TC, LayeredTarget
from typer.testing import CliRunner

from ragtomb import demo
from ragtomb.cli import app
from ragtomb.events import EventLog
from ragtomb.runner import prepare, run_together
from ragtomb.schedule import Pacer


def test_every_port_is_free_local_and_used_in_the_config():
    stack = demo.Stack()
    assert len(set(stack.ports.values())) == 4
    text = (stack.dir / "try.yml").read_text()
    for name in demo.PORTS:
        assert f"127.0.0.1:${{{name}}}:" in text  # never reachable from the network
    cfg, raw = stack.config()
    assert str(stack.ports["RAGTOMB_APP_PORT"]) in cfg.ask.url
    used = set(re.findall(r"localhost:(\d+)", str(raw)))
    assert used == {str(p) for p in stack.ports.values()}  # no default port is left: it could be somebody's database


def test_override_covers_every_published_port():
    """A service added to the stack later must not publish a fixed port in the demo."""
    class Loader(yaml.SafeLoader):
        pass

    Loader.add_constructor("!override", lambda ld, node: ld.construct_sequence(node))
    folder = demo.files()[0]
    base = yaml.safe_load((folder / "docker-compose.yml").read_text())["services"]
    over = yaml.load((folder / "try.yml").read_text(), Loader)["services"]
    assert {n for n, s in base.items() if "ports" in s} == set(over)


def test_it_only_ever_names_its_own_project():
    cmd = demo.Stack().cmd
    assert cmd[cmd.index("-p") + 1] == demo.PROJECT != "ragtomb-demo"


def test_image_tag_follows_the_code(tmp_path):
    (tmp_path / "a.py").write_text("1")
    tag = demo.image_tag(tmp_path)
    (tmp_path / "__pycache__").mkdir()
    (tmp_path / "__pycache__" / "a.pyc").write_text("x")
    assert demo.image_tag(tmp_path) == tag
    (tmp_path / "a.py").write_text("2")
    assert demo.image_tag(tmp_path) != tag


@pytest.fixture
def cli(monkeypatch, tmp_path):
    calls: list[str] = []
    monkeypatch.setattr(demo.Stack, "check_docker", lambda self: calls.append("check"))
    monkeypatch.setattr(demo.Stack, "stop", lambda self: calls.append("stop"))
    return lambda *args: (CliRunner().invoke(app, ["demo", "--results", str(tmp_path), *args]), calls)


@pytest.mark.parametrize("error", [demo.DemoError("no [luck]"), KeyboardInterrupt(), RuntimeError("bug")])
def test_the_stack_is_removed_whatever_happens(cli, monkeypatch, error):
    def boom(*a):
        raise error

    monkeypatch.setattr(demo, "run_demo", boom)
    r, calls = cli()
    assert calls == ["check", "stop"] and r.exit_code != 0


def test_missing_images_are_fetched_once(cli, monkeypatch):
    tries = []

    def run_demo(*a):
        tries.append(a)
        raise demo.MissingImages("no such image") if len(tries) == 1 else demo.DemoError("stop here")

    monkeypatch.setattr(demo, "run_demo", run_demo)
    monkeypatch.setattr(demo.Stack, "fetch_images", lambda self: tries.append("fetch"))
    r, calls = cli()
    assert tries[1] == "fetch" and len(tries) == 3 and calls[-1] == "stop" and r.exit_code == 2


def test_a_demo_that_is_already_there_is_left_alone(cli, monkeypatch):
    def taken(self):
        raise demo.DemoError("already there")

    monkeypatch.setattr(demo.Stack, "check_docker", taken)
    r, calls = cli()
    assert r.exit_code == 2 and calls == []


def test_trials_together_take_as_long_as_one(tmp_path):
    """Each trial gets its own fake app here, told apart by the question, as the real one keeps them apart by distance."""
    trials = prepare(["delete"], 6, None)
    targets = {c.token: LayeredTarget({c.exact_question, *s.p2}, lag=0.3, exact_ttl=9) for _, _, c, s in trials}

    def route(req: httpx.Request) -> httpx.Response:
        body = req.content.decode()
        token = next((t for t in targets if t in body or req.url.path.endswith(t)), None)
        res = targets[token](req)
        if req.url.path == "/docs":  # hand out the token as the id, so the delete finds its app
            return httpx.Response(201, json={"doc_id": token})
        return res

    seen = []

    async def go() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(route)) as http:
            with EventLog.for_run(tmp_path, "many") as log:
                await run_together(CFG, http, log, TC, trials, Pacer(max_in_flight=12, max_rate=2000), seen.append)

    t = time.monotonic()
    anyio.run(go)
    assert time.monotonic() - t < 2 * TC.max_wait + 3
    assert {r.trial for r in seen} == set(range(6)) and {r.status for r in seen} == {"ok"}
