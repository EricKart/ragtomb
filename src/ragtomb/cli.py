"""ragtomb command line. See docs/DESIGN.md, "CLI, outputs and CI".

Exit codes: 0 every SLO passes, 1 an SLO fails, 2 inconclusive or broken run.
"""

from __future__ import annotations

from importlib.resources import files
from pathlib import Path

import typer
from rich.console import Console

from . import __version__
from . import config as cfg

app = typer.Typer(no_args_is_help=True, add_completion=False, help=__doc__)
console = Console(stderr=True)

EXIT_OK, EXIT_SLO_FAIL, EXIT_BROKEN = 0, 1, 2


def _not_yet(week: int) -> None:
    console.print(f"[yellow]not implemented yet (build plan week {week})[/yellow]")
    raise typer.Exit(EXIT_BROKEN)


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
    import httpx

    from .preflight import Step, run_checks

    marks = {True: "[green]PASS[/green]", False: "[red]FAIL[/red]", None: "[yellow]SKIP[/yellow]"}

    def show(s: Step) -> None:
        console.print(f"  {marks[s.ok]}  {s.name}: {s.detail}")

    async def go() -> list[Step]:
        async with httpx.AsyncClient() as client:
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
    results: Path = typer.Option(Path("results"), help="Where results/<run-id>/ goes."),
) -> None:
    """Run the configured scenarios and write results/<run-id>/events.jsonl."""
    import anyio
    import httpx

    from .canary import CanaryFactory
    from .events import EventLog
    from .paraphrase import load_embedder
    from .probes import ProbeClient
    from .schedule import Pacer
    from .trial import ClassOutcome, Trial, TrialConfig, TrialResult

    try:
        c = cfg.load(config)
        wait = cfg.parse_duration(max_wait) if max_wait else c.run.max_wait
    except Exception as e:
        console.print(f"[red]config invalid:[/red] {e}")
        raise typer.Exit(EXIT_BROKEN) from e
    n = trials or c.run.trials
    scenarios = [s for s in c.run.scenarios if s == "delete"]
    for s in c.run.scenarios:
        if s != "delete":
            console.print(f"[yellow]skipping scenario {s!r}: arrives in week 3[/yellow]")
    if not scenarios:
        console.print("[red]no runnable scenario (only delete exists so far)[/red]")
        raise typer.Exit(EXIT_BROKEN)

    embed = load_embedder(c.run.embedder)
    if embed is None:
        console.print("[yellow]no embedder (install ragtomb\\[embed]): the cross-trial similarity guard is off[/yellow]")
    factory = CanaryFactory(embed)
    tc = TrialConfig(k=k, max_wait=wait, pre_t0_dwell=dwell)
    log = EventLog.for_run(results)
    console.print(f"run [bold]{log.run_id}[/bold] · {c.ask.url} · {n} trials · max_wait {wait:g}s · events {log.path}")
    log.write("run_start", config=cfg.redacted(config), trials=n, scenarios=scenarios, tc=tc.__dict__,
              embedder=c.run.embedder if embed else None)

    def fmt(o: ClassOutcome | None) -> str:
        if o is None:
            return "-"
        if o.status == "cleared":
            return f"{o.ttc_s:.2f}s (≥{o.ttc_lo_s:.2f})" + (f" flaps={o.flaps}" if o.flaps else "")
        return {"never_cleared": f">{o.observed_s:.0f}s never", "error": "ERROR"}.get(o.status, o.status)

    async def go() -> list[TrialResult]:
        out: list[TrialResult] = []
        async with httpx.AsyncClient() as http:
            pc = ProbeClient(c, http)
            for scenario in scenarios:
                for i in range(n):
                    r = await Trial(c, http, pc, log, factory.new(), i, scenario, tc, Pacer()).run()
                    out.append(r)
                    console.print(
                        f"  {scenario} #{i:<3} {r.status:<12} P1 {fmt(r.outcomes.get('P1')):<22} "
                        f"P3 {fmt(r.outcomes.get('P3')):<22} dwell {r.dwell_s or 0:.1f}s {r.reason}"
                    )
        return out

    try:
        res = anyio.run(go)
    finally:
        log.close()

    cleared = sorted(r.outcomes["P1"].ttc_s for r in res if "P1" in r.outcomes and r.outcomes["P1"].status == "cleared")
    if cleared:
        def pct(p: float) -> float:  # nearest rank; Kaplan-Meier with censoring arrives in stats.py (week 3)
            return cleared[min(len(cleared) - 1, max(0, int(-(-p * len(cleared) // 1)) - 1))]

        console.print(
            f"P1 TTC over {len(cleared)}/{len(res)} cleared trials (naive, no censoring): "
            f"min {cleared[0]:.2f}s  p50 {pct(0.5):.2f}s  p95 {pct(0.95):.2f}s  max {cleared[-1]:.2f}s"
        )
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
