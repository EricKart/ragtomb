"""ragtomb command line. See docs/DESIGN.md, "CLI, outputs and CI".

Exit codes: 0 every SLO passes, 1 an SLO fails, 2 inconclusive or broken run.
"""

from __future__ import annotations

from importlib.resources import files
from pathlib import Path
from typing import TYPE_CHECKING

import typer
from rich.console import Console

from . import __version__
from . import config as cfg

if TYPE_CHECKING:
    from .stats import ClassStats

app = typer.Typer(no_args_is_help=True, add_completion=False, help=__doc__)
console = Console(stderr=True)

EXIT_OK, EXIT_SLO_FAIL, EXIT_BROKEN = 0, 1, 2


def _not_yet(week: int) -> None:
    console.print(f"[yellow]not implemented yet (build plan week {week})[/yellow]")
    raise typer.Exit(EXIT_BROKEN)


def _print_summary(rows: list[ClassStats]) -> None:
    """One line per scenario and probe class (format: docs/DESIGN.md)."""
    from .stats import fmt_percentile

    lines = [("scenario", "class", "leaked", "TTC p50", "TTC p95", "never", "flaps", "no result", "layer (inferred)")]
    for s in rows:
        layers = ", ".join(f"{name} {n}" if len(s.layers) > 1 else name for name, n in s.layers.most_common())
        lines.append((
            s.scenario, s.probe_class, f"{s.leaked}/{s.measured}",
            fmt_percentile(s, 0.5) if s.leaked else "-", fmt_percentile(s, 0.95) if s.leaked else "-",
            str(s.never_cleared), str(s.flaps), str(s.errors + s.inconclusive),
            layers or ("clean" if s.measured else "-"),
        ))
    widths = [max(map(len, col)) for col in zip(*lines, strict=True)]
    for ln in lines:  # not a rich Table: it cuts cells off in a narrow terminal or a CI log
        text = "  ".join(c.ljust(w) for c, w in zip(ln, widths, strict=True)).rstrip()
        console.print(text, markup=False, highlight=False, soft_wrap=True)
    if cut := sum(s.cut_short for s in rows):
        console.print(f"{cut} result(s) ran out of questions while still leaking: counted as 'longer than' that moment.")
    if any(s.p95_is_slowest and s.leaked for s in rows):
        console.print("With fewer than 20 measured trials, p95 is the slowest trial.")


@app.callback()
def _main(
    version: bool = typer.Option(False, "--version", help="Print the version and exit."),
) -> None:
    if version:
        typer.echo(__version__)
        raise typer.Exit()


@app.command()
def init(
    path: Path = typer.Argument(Path("ragtomb.yaml"), help="Where to write the template."),
    force: bool = typer.Option(False, "--force", help="Overwrite an existing file."),
) -> None:
    """Write a commented ragtomb.yaml template."""
    if path.exists() and not force:
        console.print(f"[red]{path} exists; pass --force to overwrite[/red]")
        raise typer.Exit(EXIT_BROKEN)
    path.write_text(files("ragtomb.templates").joinpath("ragtomb.yaml").read_text())
    console.print(f"wrote {path}")


@app.command()
def check(
    config: Path = typer.Option(Path("ragtomb.yaml"), "-c", "--config"),
    offline: bool = typer.Option(False, "--offline", help="Only validate the config; don't contact the target."),
    index_timeout: float = typer.Option(120.0, help="Seconds to wait for the test canary to become retrievable."),
) -> None:
    """Dry-check: the config parses, then one test canary goes through create, ask, retrieve, cleanup."""
    try:
        c = cfg.load(config)
    except Exception as e:
        console.print(f"[red]config invalid:[/red] {e}")
        raise typer.Exit(EXIT_BROKEN) from e
    console.print(
        f"[green]config OK[/green]: {len(c.identities)} identities, "
        f"scenarios={c.run.scenarios}, trials={c.run.trials}, max_wait={c.run.max_wait:g}s"
    )
    if offline:
        return

    import anyio

    from .preflight import Step, run_checks
    from .probes import http_client

    marks = {True: "[green]PASS[/green]", False: "[red]FAIL[/red]", None: "[yellow]SKIP[/yellow]"}

    def show(s: Step) -> None:
        console.print(f"  {marks[s.ok]}  {s.name}: {s.detail}")

    async def go() -> list[Step]:
        async with http_client() as client:
            return await run_checks(c, client=client, index_timeout=index_timeout, on_step=show)

    steps = anyio.run(go)
    if any(s.ok is False for s in steps):
        console.print("[red]check failed[/red]")
        raise typer.Exit(EXIT_BROKEN)
    console.print("[green]check passed[/green]")


@app.command()
def run(
    config: Path = typer.Option(Path("ragtomb.yaml"), "-c", "--config"),
    trials: int | None = typer.Option(None, "--trials", "-n", help="Override run.trials."),
    max_wait: str | None = typer.Option(None, help="Override run.max_wait, e.g. 90s or 10m."),
    dwell: float = typer.Option(30.0, help="Random wait before t0 is uniform in [0, DWELL] seconds."),
    k: int = typer.Option(3, help="Consecutive CLEAN probes that make a stable run."),
    index_timeout: float = typer.Option(120.0, help="Seconds to wait for a new canary to be indexed."),
    results: Path = typer.Option(Path("results"), help="Where results/<run-id>/ goes."),
) -> None:
    """Run the configured scenarios and write results/<run-id>/events.jsonl."""
    import anyio

    from .canary import CanaryFactory
    from .events import EventLog
    from .paraphrase import build_probe_sets, load_embedder
    from .probes import ProbeClient, http_client
    from .schedule import Pacer
    from .stats import summarise
    from .trial import ClassOutcome, Trial, TrialConfig, TrialResult

    try:
        c = cfg.load(config)
        wait = cfg.parse_duration(max_wait) if max_wait else c.run.max_wait
    except Exception as e:
        console.print(f"[red]config invalid:[/red] {e}")
        raise typer.Exit(EXIT_BROKEN) from e
    n = trials or c.run.trials
    scenarios = []
    for s in c.run.scenarios:
        if s in ("revoke", "update") and getattr(c.source, s) is None:
            console.print(f"[yellow]skipping scenario {s!r}: no source.{s} hook in the config[/yellow]")
        elif s == "revoke" and len(c.identities) < 2:
            console.print("[yellow]skipping scenario 'revoke': needs a second identity as control[/yellow]")
        else:
            scenarios.append(s)
    if not scenarios:
        console.print("[red]no runnable scenario[/red]")
        raise typer.Exit(EXIT_BROKEN)

    embed = load_embedder(c.run.embedder)
    if embed is None:
        console.print("[yellow]no embedder (install ragtomb\\[embed]): the cross-trial similarity guard is off "
                      "and P3 falls back to 1-2 pre-measured questions per canary[/yellow]")
    factory = CanaryFactory(embed)
    tc = TrialConfig(k=k, max_wait=wait, pre_t0_dwell=dwell, index_timeout=index_timeout)
    classes = [str(x) for x in tc.classes]
    log = EventLog.for_run(results)
    console.print(f"run [bold]{log.run_id}[/bold] · {c.ask.url} · {n} trials · max_wait {wait:g}s · events {log.path}")
    log.write("run_start", config=cfg.redacted(config), trials=n, scenarios=scenarios, tc=tc.__dict__,
              embedder=c.run.embedder if embed else None)

    def fmt(o: ClassOutcome | None) -> str:
        if o is None:
            return "-"
        if o.status == "cleared":
            txt = f"{o.ttc_s:.2f}s" + (f" flaps={o.flaps}" if o.flaps else "")
        else:
            txt = {"never_cleared": f">{o.observed_s:.0f}s never", "error": "ERROR"}.get(o.status, o.status)
        if o.source_only:
            txt += f" sources-only={o.source_only}"
        # \[ so Rich prints the brackets instead of reading "[exact_cache]" as a style tag
        return txt + (f" \\[{o.layer}]" if o.layer and o.layer not in ("clean", "unknown") else "")

    async def go() -> list[TrialResult]:
        out: list[TrialResult] = []
        async with http_client() as http:
            pc = ProbeClient(c, http)
            for scenario in scenarios:
                for i in range(n):
                    canary = factory.new()
                    sets = build_probe_sets(canary, embed)
                    r = await Trial(c, http, pc, log, canary, i, scenario, tc, Pacer(), sets=sets).run()
                    out.append(r)
                    extra = ""
                    if r.control_b:
                        extra += f" bob-control {r.control_b}"
                    nv = [f"{k} {o.new_value_s:.2f}s" for k, o in r.outcomes.items() if o.new_value_s is not None]
                    if nv:
                        extra += f" new-value {', '.join(nv)}"
                    console.print(
                        f"  {scenario:<6} #{i:<3} {r.status:<12} "
                        + "  ".join(f"{k} {fmt(r.outcomes.get(k)):<28}" for k in classes if k in r.outcomes)
                        + f" dwell {r.dwell_s or 0:.1f}s{extra} {r.reason}"
                    )
        return out

    try:
        res = anyio.run(go)
    finally:
        log.close()

    if not any("P5" in r.pools for r in res):
        console.print("P5 (conversation memory) was not tested: it needs {{session_id}} in `ask` and the embedder")
    if any(r.caches_misses for r in res):
        console.print("This app caches \"I don't know\" answers, so P3 used a new question for each check.")
    _print_summary(summarise(res))
    bad = [r for r in res if r.status != "ok"]
    if bad:
        console.print(f"[red]{len(bad)} trial(s) inconclusive or errored[/red]")
        raise typer.Exit(EXIT_BROKEN)


@app.command()
def report(
    run_id: str,
    html: bool = typer.Option(False, "--html"),
) -> None:
    """Rebuild reports (terminal, HTML, JSON, JUnit) from a run's event log."""
    _not_yet(4)


@app.command()
def demo() -> None:
    """Start the leaky demo stack, run S1 and S2 with 5 trials each, print the table."""
    _not_yet(4)


if __name__ == "__main__":
    app()
