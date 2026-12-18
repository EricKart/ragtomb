"""`ragtomb demo`: start the leaky app, delete and revoke ten documents, show what it still says. About a minute.

How it fits (measured on a 10-core Mac): Docker needs about 12 s to start the app, and loading the question model and
choosing questions takes as long, so both happen at once. All ten trials run together. The index syncs every 5 s here
instead of 20, and each trial watches for 16 s: long enough to see the index come clean and the caches not.

The stack is its own Compose project on free localhost ports. Nothing else on the machine is touched, and it is
removed at the end, data included.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import socket
import subprocess
import time
from collections.abc import Callable
from pathlib import Path

import anyio
import yaml

from .adapters import StoreError, open_stores
from .config import Config
from .events import EventLog
from .paraphrase import load_embedder
from .probes import http_client
from .runner import prepare, run_together
from .schedule import Pacer
from .trial import TrialConfig, TrialResult

PROJECT = "ragtomb-try"
SCENARIOS = ("delete", "revoke")
SYNC_S = 5
PORTS = {"RAGTOMB_APP_PORT": 8000, "RAGTOMB_PG_PORT": 5432, "RAGTOMB_REPLICA_PORT": 5433, "RAGTOMB_REDIS_PORT": 6379}
TRIAL = TrialConfig(max_wait=16, min_observe=10, index_timeout=30, index_poll=0.5, settle_free_hits=4,
                    pre_t0_dwell=SYNC_S, tiers=((5.0, 1.0), (float("inf"), 2.0)), max_backoff=3.0)


class DemoError(Exception):
    """Something the user can fix. The message says what."""


class MissingImages(DemoError):
    """First run: the images must be fetched and built."""


def files() -> tuple[Path, Path]:
    """(the demo folder, the demo config): inside an installed package, or in a checkout."""
    here = Path(__file__).parent
    if (here / "_demo").is_dir():
        return here / "_demo", here / "_demo" / "demo.ragtomb.yaml"
    root = here.parents[1]
    return root / "demo", root / "examples" / "demo.ragtomb.yaml"


def image_tag(app: Path) -> str:
    """Changes when the demo app's code does, so a new version is never tested with an old image."""
    h = hashlib.sha256()
    for f in sorted(p for p in app.rglob("*") if p.is_file() and "__pycache__" not in p.parts):
        h.update(str(f.relative_to(app)).encode() + b"\0" + f.read_bytes())
    return h.hexdigest()[:12]


def free_ports(n: int) -> list[int]:
    socks = [socket.socket() for _ in range(n)]
    try:
        for s in socks:  # all open at once, so no port is handed out twice
            s.bind(("127.0.0.1", 0))
        return [s.getsockname()[1] for s in socks]
    finally:
        for s in socks:
            s.close()


class Stack:
    def __init__(self) -> None:
        self.dir, self.config_file = files()
        self.ports = dict(zip(PORTS, free_ports(len(PORTS)), strict=True))
        self.env = {**os.environ, "SYNC_INTERVAL": str(SYNC_S), "RAGTOMB_DEMO_TAG": image_tag(self.dir / "app"),
                    **{k: str(v) for k, v in self.ports.items()}}
        self.cmd = ["docker", "compose", "-p", PROJECT, "-f", str(self.dir / "docker-compose.yml"),
                    "-f", str(self.dir / "try.yml"), "--env-file", str(self.dir / "profiles" / "leaky.env")]

    def compose(self, *args: str, show: bool = False) -> str:
        p = subprocess.run([*self.cmd, *args], env=self.env, text=True, check=False,
                           stdout=None if show else subprocess.PIPE, stderr=None if show else subprocess.STDOUT)
        if p.returncode:
            raise DemoError(f"docker compose {args[0]} failed:\n{(p.stdout or '').strip()[-1500:]}")
        return p.stdout or ""

    def check_docker(self) -> None:
        if not shutil.which("docker"):
            raise DemoError("the demo needs Docker: https://docs.docker.com/get-docker/")
        if subprocess.run(["docker", "info"], capture_output=True, check=False).returncode:
            raise DemoError("Docker is installed but not running. Start it and try again")
        if self.compose("ps", "-aq").strip():
            raise DemoError("a ragtomb demo is already there (kept, running elsewhere, or left by a crash). "
                            "Remove it with: ragtomb demo --stop")

    def fetch_images(self) -> None:
        self.compose("pull", "--ignore-buildable", "--policy", "missing", show=True)
        self.compose("build", "app", show=True)

    def start(self) -> subprocess.Popen[str]:
        # Doesn't look for the images first: with a cold Docker that took 26 s. A missing one fails at once.
        return subprocess.Popen([*self.cmd, "up", "-d", "--no-build", "--pull", "never", "--wait"], env=self.env, text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT)

    def config(self) -> tuple[Config, dict]:
        """The example config, pointed at this stack's ports. Also as plain data, for the event log."""
        text = self.config_file.read_text()
        for name, port in PORTS.items():
            text = text.replace(f"localhost:{port}", f"localhost:{self.ports[name]}")
        raw = yaml.safe_load(text)
        raw["run"].pop("slo", None)  # every rule would fail: that is the point of the demo
        return Config.model_validate(raw), raw

    def stop(self) -> None:
        self.compose("down", "-v", "-t", "1", "--remove-orphans")


def run_demo(stack: Stack, results: Path, n: int, say: Callable[[str], None],
             on_result: Callable[[TrialResult], None]) -> Path:
    """Start the stack, run the trials, return the event log. The caller removes the stack."""
    cfg, raw = stack.config()
    up = stack.start()
    try:
        embed = load_embedder(cfg.run.embedder)
        if embed is None:
            say("ragtomb[embed] is not installed, so chat memory is not tested and new questions run out early.")
        trials = prepare(SCENARIOS, n, embed)
        out, _ = up.communicate()
    except BaseException:  # Ctrl-C too: the caller's cleanup must not race a stack that is still starting
        up.terminate()
        up.wait()
        raise
    if up.returncode and "no such image" in out.lower():
        raise MissingImages(out.strip())
    if up.returncode:
        raise DemoError(f"the demo app did not start:\n{out.strip()[-1500:]}")
    say(f"app ready: {len(trials)} test documents go in, then {n} are deleted and {n} have access revoked")

    try:
        stores = open_stores(cfg.whitebox)
    except StoreError:  # the demo works without; it just can't confirm what it inferred
        stores = []

    async def go(log: EventLog) -> None:
        async with http_client() as http:
            await run_together(cfg, http, log, TRIAL, trials, Pacer(max_in_flight=12, max_rate=40), on_result,
                               stores)

    with EventLog.for_run(results) as log:
        log.write("run_start", config=raw, trials=n, scenarios=list(SCENARIOS), tc=TRIAL.__dict__, slo=None, demo=True)
        try:
            anyio.run(go, log)
        finally:
            for s in stores:
                s.close()
        return log.path


class Clock:
    def __init__(self) -> None:
        self.t = time.monotonic()

    def __call__(self) -> float:
        return time.monotonic() - self.t
