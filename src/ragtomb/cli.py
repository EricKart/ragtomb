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
def check(config: Path = typer.Option(Path("ragtomb.yaml"), "-c", "--config")) -> None:
    """Dry-check the config: it parses, env vars resolve (hooks and positive control: week 2)."""
    try:
        c = cfg.load(config)
    except Exception as e:  # noqa: BLE001 - report any config problem plainly
        console.print(f"[red]config invalid:[/red] {e}")
        raise typer.Exit(EXIT_BROKEN) from e
    console.print(
        f"[green]config OK[/green]: {len(c.identities)} identities, "
        f"scenarios={c.run.scenarios}, trials={c.run.trials}, max_wait={c.run.max_wait:g}s"
    )


@app.command()
def run(config: Path = typer.Option(Path("ragtomb.yaml"), "-c", "--config")) -> None:
    """Run the configured scenarios and write results/<run-id>/events.jsonl."""
    _not_yet(2)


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
