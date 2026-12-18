"""ragtomb command line. See docs/DESIGN.md, "CLI, outputs and CI".

Exit codes: 0 every SLO passes, 1 an SLO fails, 2 inconclusive or broken run.
"""

from __future__ import annotations

from importlib.resources import files
from pathlib import Path
from typing import TYPE_CHECKING

import typer
from rich.console import Console
from rich.markup import escape

from . import __version__
from . import config as cfg

if TYPE_CHECKING:
    from .adapters import Store

app = typer.Typer(no_args_is_help=True, add_completion=False, help=__doc__)
console = Console(stderr=True)

EXIT_OK, EXIT_SLO_FAIL, EXIT_BROKEN = 0, 1, 2


def _open_stores(c: cfg.Config) -> list[Store]:
    """The stores under `whitebox`, or none with a warning: they only confirm layers, so a run goes on without."""
    from .adapters import StoreError, open_stores

    try:
        return open_stores(c.whitebox)
    except StoreError as e:
        console.print(f"[yellow]layers will not be confirmed:[/yellow] {escape(str(e))}", highlight=False)
        return []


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

    stores = _open_stores(c)

    async def go() -> list[Step]:
        async with http_client() as client:
            return await run_checks(c, client=client, index_timeout=index_timeout, on_step=show, stores=stores)

    try:
        steps = anyio.run(go)
    finally:
        for s in stores:
            s.close()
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
    slo: str | None = typer.Option(None, help="Override run.slo, e.g. 'delete.p95 < 60s'. Pass '' for none."),
    results: Path = typer.Option(Path("results"), help="Where results/<run-id>/ goes."),
) -> None:
    """Run the configured scenarios and write results/<run-id>/events.jsonl.

    Exits 1 if an SLO is broken, 2 if something could not be measured, 0 otherwise."""
    import anyio

    from .events import EventLog
    from .paraphrase import load_embedder
    from .probes import http_client
    from .report import load_report
    from .report.terminal import render
    from .runner import run_one_by_one
    from .slo import longest_limit, parse_slos
    from .trial import ClassOutcome, TrialConfig, TrialResult

    try:
        c = cfg.load(config)
        wait = cfg.parse_duration(max_wait) if max_wait else c.run.max_wait
        rules = c.run.slo if slo is None else slo
        limit = longest_limit(parse_slos(rules))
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
    if limit and wait < limit + 15:  # K CLEANs, 5 s apart, must fit in after the limit
        console.print(f"[yellow]an SLO mentions {limit:g}s but max_wait is {wait:g}s: a system that is still leaking "
                      "by then can't be judged. Raise --max-wait[/yellow]")
    tc = TrialConfig(k=k, max_wait=wait, pre_t0_dwell=dwell, index_timeout=index_timeout)
    classes = [str(x) for x in tc.classes]
    log = EventLog.for_run(results)
    console.print(f"run [bold]{log.run_id}[/bold] · {c.ask.url} · {n} trials · max_wait {wait:g}s · events {log.path}")
    log.write("run_start", config=cfg.redacted(config), trials=n, scenarios=scenarios, tc=tc.__dict__, slo=rules,
              embedder=c.run.embedder if embed else None)

    stores = _open_stores(c)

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
        return txt + (f" \\[{o.layer}]" if o.layer and o.layer not in ("clean", "unknown") else "") + (
            {"confirmed": " ✓", "contradicted": " ✗"}.get(o.inside or "", ""))

    def show(r: TrialResult) -> None:
        extra = f" bob-control {r.control_b}" if r.control_b else ""
        nv = [f"{k} {o.new_value_s:.2f}s" for k, o in r.outcomes.items() if o.new_value_s is not None]
        if nv:
            extra += f" new-value {', '.join(nv)}"
        console.print(
            f"  {r.scenario:<6} #{r.trial:<3} {r.status:<12} "
            + "  ".join(f"{k} {fmt(r.outcomes.get(k)):<28}" for k in classes if k in r.outcomes)
            + f" dwell {r.dwell_s or 0:.1f}s{extra} {r.reason}"
        )

    async def go() -> None:
        async with http_client() as http:
            await run_one_by_one(c, http, log, tc, scenarios, n, embed, show, stores)

    try:
        anyio.run(go)
    finally:
        log.close()
        for s in stores:
            s.close()

    r = load_report(log.path)
    console.print()
    render(r, console)
    console.print(f"HTML report: ragtomb report {r.run_id} --html --results {results}", highlight=False, soft_wrap=True)
    raise typer.Exit(r.exit_code)


@app.command()
def report(
    run_id: str = typer.Argument("latest", help="Run to report on: its folder name under --results, or 'latest'."),
    html: bool = typer.Option(False, "--html", help="Write report.html."),
    json_: bool = typer.Option(False, "--json", help="Write report.json."),
    junit: bool = typer.Option(False, "--junit", help="Write junit.xml for CI."),
    slo: str | None = typer.Option(None, help="Judge the run by these SLOs instead of the ones it was started with."),
    results: Path = typer.Option(Path("results"), help="Where the runs are."),
) -> None:
    """Rebuild a run's reports from its event log, without probing again. Exits 0 if the log can be read."""
    import json

    from .report import load_report, to_dict
    from .report.html import to_html
    from .report.junit import to_junit
    from .report.terminal import render

    if run_id == "latest":  # run ids start with the time, so the last one by name is the newest
        runs = sorted(p.parent.name for p in results.glob("*/events.jsonl"))
        if not runs:
            console.print(f"[red]no runs in {results}/[/red]")
            raise typer.Exit(EXIT_BROKEN)
        run_id = runs[-1]
    folder = results / run_id
    try:
        r = load_report(folder / "events.jsonl", slo)
    except (OSError, ValueError) as e:
        console.print(f"[red]can't build the report:[/red] {e}")
        raise typer.Exit(EXIT_BROKEN) from e
    planned = f" of {r.planned}" if r.planned else ""
    console.print(f"ragtomb · run {r.run_id} · {r.target} · {len(r.results)}{planned} trials", highlight=False)
    render(r, console)
    files = ((html, "report.html", lambda: to_html(r)), (junit, "junit.xml", lambda: to_junit(r)),
             (json_, "report.json", lambda: json.dumps(to_dict(r), indent=2, ensure_ascii=False) + "\n"))
    for wanted, name, build in files:
        if wanted:
            (folder / name).write_text(build(), encoding="utf-8")
            console.print(f"wrote {folder / name}", highlight=False, soft_wrap=True)


@app.command()
def demo(
    trials: int = typer.Option(5, "--trials", "-n", min=1, max=10, help="Documents to delete, and to revoke."),
    keep: bool = typer.Option(False, "--keep", help="Leave the app running afterwards."),
    stop: bool = typer.Option(False, "--stop", help="Only remove a demo that is still there."),
    results: Path = typer.Option(Path("results"), help="Where results/<run-id>/ goes."),
) -> None:
    """Start an app that leaks on purpose, delete and revoke documents, and show what it still says. Needs Docker."""
    from .demo import SYNC_S, Clock, DemoError, MissingImages, Stack, run_demo
    from .report import load_report
    from .report.html import to_html
    from .report.terminal import render
    from .trial import TrialResult

    stack = Stack()
    clock = Clock()

    def say(text: str) -> None:
        console.print(f"{clock():4.0f} s  {text}", markup=False, highlight=False, soft_wrap=True)

    def fail(e: Exception) -> typer.Exit:
        console.print(f"[red]demo failed:[/red] {escape(str(e))}", highlight=False)
        return typer.Exit(EXIT_BROKEN)

    if stop:
        try:
            stack.stop()
        except (DemoError, OSError) as e:
            raise fail(e) from e
        console.print("demo removed")
        return
    try:
        stack.check_docker()
    except DemoError as e:
        raise fail(e) from e

    done: list[TrialResult] = []

    def show(r: TrialResult) -> None:
        done.append(r)
        if r.status != "ok":
            say(f"{r.scenario} #{r.trial}: {r.status}, {r.reason}")
        elif len(done) in (1, 2 * trials):
            say(f"{len(done)} of {2 * trials} trials done")

    say("starting the leaky app and choosing questions")
    try:
        try:
            path = run_demo(stack, results, trials, say, show)
        except MissingImages:
            console.print("First run: fetching and building the demo images (about 1.5 GB, a few minutes).")
            stack.fetch_images()
            clock = Clock()
            path = run_demo(stack, results, trials, say, show)
        r = load_report(path)
        page = path.parent / "report.html"
        page.write_text(to_html(r), encoding="utf-8")
        console.print()
        render(r, console)
        console.print(
            f"\nP1 asks the same question again, P2 rewords it, P3 is new, P5 follows up in an old chat. This app's "
            f"index syncs every {SYNC_S} s, so P3 comes clean quickly. Its caches and chat memory are never told, so the "
            f"others keep quoting documents that are gone.\n\nCharts: {page}\nYour own app: ragtomb init",
            markup=False, highlight=False, soft_wrap=True)
        say("done")
    except DemoError as e:
        raise fail(e) from e
    finally:
        if keep:
            console.print(f"The app is at http://localhost:{stack.ports['RAGTOMB_APP_PORT']}. "
                          "Remove it with: ragtomb demo --stop", highlight=False, soft_wrap=True)
        else:
            console.print("removing the demo app")
            try:
                stack.stop()
            except DemoError as e:
                console.print(f"[red]could not remove it:[/red] {escape(str(e))}\nTry: ragtomb demo --stop")
    raise typer.Exit(r.exit_code)


if __name__ == "__main__":
    app()
