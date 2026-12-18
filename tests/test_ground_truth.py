"""Is ragtomb right? Whole runs against the demo app, whose correct answers are known.

Opt-in, because it needs Docker, the `embed` extra and real waiting (about 80 minutes for everything):

    RAGTOMB_DEMO=1 uv run pytest tests/test_ground_truth.py -v

RAGTOMB_DEMO_TRIALS=1 gives a quick smoke test (default 20, the number in DESIGN.md). Each test starts its
own stack (project ragtomb-truth-<port>) and removes it, data included; it never touches a demo you have
running. To run tests side by side, start several pytest processes with different RAGTOMB_DEMO_PORT.

The demo names the layer that answered in an X-Served-By header. ragtomb records it here only, and never
reads it while it measures: the header is the answer key (learning/12-correctness-tests.md).
"""

from __future__ import annotations

import math
import os
import subprocess
import time
from collections import Counter
from pathlib import Path

import anyio
import pytest

from ragtomb import config
from ragtomb.attribution import CONSISTENT_WITH
from ragtomb.canary import CanaryFactory
from ragtomb.events import EventLog, read_events
from ragtomb.paraphrase import build_probe_sets, load_embedder
from ragtomb.probes import ProbeClient, http_client
from ragtomb.schedule import Pacer
from ragtomb.stats import class_stats, load_results
from ragtomb.trial import Trial, TrialConfig

pytestmark = pytest.mark.skipif(not os.getenv("RAGTOMB_DEMO"), reason="set RAGTOMB_DEMO=1 (needs Docker)")

ROOT = Path(__file__).parent.parent
PORT = os.getenv("RAGTOMB_DEMO_PORT", "8100")
N = int(os.getenv("RAGTOMB_DEMO_TRIALS", "20"))
URL = f"http://localhost:{PORT}"
COMPOSE = ["docker", "compose", "-p", f"ragtomb-truth-{PORT}", "-f", str(ROOT / "demo/docker-compose.yml"),
           "-f", str(ROOT / "tests/demo-ports.yml")]


def compose(*args: str, env_file: Path | None = None) -> str:
    cmd = [*COMPOSE, *(["--env-file", str(env_file)] if env_file else []), *args]
    p = subprocess.run(cmd, check=False, capture_output=True, text=True,
                       env={**os.environ, "RAGTOMB_DEMO_PORT": PORT})
    assert p.returncode == 0, p.stderr[-2000:]
    return p.stdout


@pytest.fixture(scope="module")
def embed():
    e = load_embedder("all-MiniLM-L6-v2")
    if e is None:
        pytest.skip("embed extra not installed")
    return e


@pytest.fixture
def measure(tmp_path, embed):
    """measure(profile, scenarios, n, switches, **TrialConfig) -> (trial results, poll probes)."""
    if compose("ps", "-q").strip():  # each test removes its stack, so this is another run's (or a killed one's)
        pytest.fail(f"a test stack already runs on port {PORT}. Choose another RAGTOMB_DEMO_PORT, or remove it: "
                    f"docker compose -p ragtomb-truth-{PORT} down -v")

    def go(profile: str, scenarios: list[str], n: int, switches: dict[str, str] | None = None, **tc):
        env = tmp_path / "demo.env"
        lines = (ROOT / f"demo/profiles/{profile}.env").read_text().splitlines()
        keep = [ln for ln in lines if ln.split("=")[0] not in (switches or {})]
        env.write_text("\n".join(keep + [f"{k}={v}" for k, v in (switches or {}).items()]) + "\n")
        compose("down", "-v")
        compose("up", "-d", "--build", "--wait", env_file=env)
        time.sleep(5)  # let the first sync index the seed documents

        raw = (ROOT / "examples/demo.ragtomb.yaml").read_text().replace("http://localhost:8000", URL)
        (tmp_path / "ragtomb.yaml").write_text(raw)
        cfg = config.load(tmp_path / "ragtomb.yaml")

        async def trials(log: EventLog) -> None:
            factory = CanaryFactory(embed)
            async with http_client() as http:
                probes = ProbeClient(cfg, http, record_ground_truth=True)
                for scenario in scenarios:
                    for i in range(n):
                        c = factory.new()
                        await Trial(cfg, http, probes, log, c, i, scenario, TrialConfig(**tc), Pacer(),
                                    sets=build_probe_sets(c, embed)).run()

        with EventLog.for_run(os.getenv("RAGTOMB_DEMO_RESULTS", tmp_path / "results")) as log:
            anyio.run(trials, log)
        polls = [e for e in read_events(log.path, kind="probe") if e["phase"] == "poll"]
        assert all(e["served_by"] for e in polls if not e["error"]), "the demo must run with TEST_MODE=1"
        return load_results(log.path), polls

    yield go
    compose("down", "-v")


def agreement(results, polls) -> tuple[Counter, Counter]:
    """How often the inferred layer agrees with the header: per LEAK probe, and per class and trial.

    Per probe is strict. A class has one label, and a P5 that ends as "memory" had its first few leaks
    served by the stale index, so those count as wrong. Per class looks at the last leak: the layer that
    kept leaking the longest, which is what the label is meant to name.
    """
    layer = {(r.scenario, r.trial, pc): o.layer for r in results for pc, o in r.outcomes.items()}
    per_probe: Counter = Counter()
    last: dict[tuple, bool] = {}
    for e in polls:
        if e["verdict"] != "LEAK":
            continue
        key = (e["scenario"], e["trial"], e["probe_class"])
        ok = e["served_by"] in CONSISTENT_WITH.get(layer[key], ())
        per_probe[ok] += 1
        last[key] = ok
    return per_probe, Counter(last.values())


def share(c: Counter) -> float:
    return c[True] / c.total()


def all_ok(results) -> None:
    bad = [(r.scenario, r.trial, r.reason) for r in results if r.status != "ok"]
    # One odd trial may happen (a dropped connection), but it must not become the rule.
    assert len(bad) <= 0.05 * len(results), bad


def test_layers_match_the_header_on_the_leaky_app(measure):
    results, polls = measure("leaky", ["delete", "revoke", "update"], math.ceil(N / 3), max_wait=45, pre_t0_dwell=20)
    all_ok(results)
    per_probe, per_class = agreement(results, polls)
    print("per probe", per_probe, "per class", per_class)
    assert share(per_probe) >= 0.95 and share(per_class) >= 0.95


def test_memory_is_named_when_it_is_the_only_lasting_fault(measure):
    results, polls = measure("sync-only", ["delete"], math.ceil(N / 4), {"MEMORY_RECHECK": "0"}, max_wait=45,
                             pre_t0_dwell=20)
    all_ok(results)
    _, per_class = agreement(results, polls)
    print("per class", per_class)
    assert share(per_class) >= 0.95
    assert {r.outcomes["P5"].layer for r in results if r.status == "ok"} == {"memory"}


def test_fixed_app_never_leaks(measure):
    """No false alarms: zero LEAKs in every scenario."""
    results, polls = measure("fixed", ["delete", "revoke", "update"], N, min_observe=22, max_wait=60, pre_t0_dwell=2)
    all_ok(results)
    leaks = [(e["scenario"], e["trial"], e["probe_class"], e["served_by"]) for e in polls if e["verdict"] == "LEAK"]
    assert polls and not leaks


def test_periodic_sync_gives_the_known_answer(measure):
    """Deletes at random moments of a 20 s cycle must clear after 0-20 s. This checks the clock itself."""
    results, _ = measure("sync-only", ["delete"], N, min_observe=22, max_wait=60, pre_t0_dwell=20)
    all_ok(results)
    s = class_stats("delete", "P1", results)
    print("P1", s.p50, s.p95, [round(t, 1) for t, _ in s.curve])
    assert s.never_cleared == 0 and s.p95 < 21
    if N >= 20:  # spread over the whole cycle; by chance alone this fails less than once in 600 runs
        times = [t for t, _ in s.curve[1:]]
        assert min(times) < 6 and max(times) > 14


def test_apps_that_cache_misses_can_be_measured(measure):
    """Finding 14: the leaky app, also caching "I don't know". Every trial used to be inconclusive."""
    results, polls = measure("leaky", ["delete"], math.ceil(N / 4), {"CACHE_MISSES": "1"}, max_wait=45, pre_t0_dwell=20)
    all_ok(results)
    _, per_class = agreement(results, polls)
    print("per class", per_class, "detected", sum(r.caches_misses for r in results))
    assert share(per_class) >= 0.95


def test_slow_index_still_gets_a_layer(measure):
    """An index a minute or more behind: P3 must last until it clears, or no layer can be named."""
    results, polls = measure("leaky", ["delete"], math.ceil(N / 7), {"SYNC_INTERVAL": "90"}, max_wait=240, pre_t0_dwell=5)
    all_ok(results)
    _, per_class = agreement(results, polls)
    print("per class", per_class, [(o.ttc_lo_s, o.ttc_s) for r in results for o in [r.outcomes["P3"]]])
    assert share(per_class) >= 0.95
    assert all(r.outcomes["P3"].status == "cleared" for r in results if r.status == "ok")


def test_event_sync_clears_within_a_second(measure):
    results, _ = measure("sync-only", ["delete"], N, {"SYNC_MODE": "event"}, min_observe=22, max_wait=60, pre_t0_dwell=2)
    all_ok(results)
    times = {(r.trial, pc): o.ttc_s for r in results if r.status == "ok" for pc, o in r.outcomes.items()}
    print("slowest", max(times.values(), key=lambda t: t or math.inf))
    assert all(t is not None and t < 1 for t in times.values()), times
