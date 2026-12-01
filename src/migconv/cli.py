"""`migconv` command-line interface."""

from __future__ import annotations

import json
import os
from pathlib import Path

import typer
from rich.console import Console
from rich.table import Table

from . import __version__
from .assess import TARGETS
from .issues import RULES

app = typer.Typer(add_completion=False, no_args_is_help=True,
                  help="Convert and assess SQL Server / Oracle database code for AWS, Google Cloud and Azure.")
console = Console()

SOURCES = typer.Argument(..., help="Source files or folders (.sql, .pks, .pkb, .prc ...)")


def _version(value: bool) -> None:
    if value:
        console.print(f"migconv {__version__}")
        raise typer.Exit()


@app.callback()
def main(version: bool = typer.Option(False, "--version", callback=_version, is_eager=True)) -> None:
    pass


def _maps(items: list[str]) -> dict[str, str]:
    out = {}
    for m in items:
        if "=" not in m:
            raise typer.BadParameter(f"--map expects source=target, got {m}")
        a, b = m.split("=", 1)
        out[a.strip()] = b.strip()
    return out


def _formats(s: str) -> list[str]:
    return [f.strip() for f in s.split(",") if f.strip()]


@app.command()
def convert(
    sources: list[Path] = SOURCES,
    target: str = typer.Option("postgres", help="Target service, see `migconv targets`"),
    dialect: str = typer.Option("auto", help="auto | tsql | oracle"),
    schema_map: list[str] = typer.Option([], "--map", help="Schema mapping, e.g. --map dbo=core"),
    snake_case: bool = typer.Option(False, help="CamelCase -> snake_case identifiers"),
    app_code: list[Path] = typer.Option([], "--app", help="Application code to scan for embedded SQL"),
    out: Path = typer.Option(Path("migconv-out"), "--out", "-o"),
    formats: str = typer.Option("html,json,md,junit", "--format", "-f"),
    check_dsn: str = typer.Option(None, help="PostgreSQL DSN: compile every converted object (rolled back)"),
    schema_sql: Path = typer.Option(None, help="DDL to create the target tables before compiling (rolled back)"),
    project: str = typer.Option("Database code conversion"),
    fail_on: str = typer.Option("error", help="error | warning | never (CI exit code)"),
) -> None:
    """Convert routines, triggers, views and packages; assess them; write code, reports and evidence."""
    from .appscan import scan_app
    from .compile import compile_check
    from .convert import run_conversion, write_code
    from .evidence import write_manifest
    from .naming import Naming
    from .report import write_reports

    if target not in TARGETS:
        raise typer.BadParameter(f"Unknown target {target}. Run `migconv targets`.")
    maps = _maps(schema_map)
    with console.status("Converting…"):
        run = run_conversion(list(sources), target, None if dialect == "auto" else dialect, maps, snake_case, project)
        if app_code:
            default = "oracle" if run.source_dialect == "oracle" else "tsql"
            run.app_sql = scan_app(list(app_code), dialect, Naming(maps, snake_case), default)
        if check_dsn:
            compile_check(run, check_dsn, schema_sql)
    files = write_code(run, out)
    files += write_reports(run, _formats(formats), out)
    manifest = write_manifest(run, out, files)
    _summary(run)
    console.print(f"  [dim]output:[/] {out}  [dim]evidence:[/] {manifest.name}"
                  f" ({'signed' if os.environ.get('MIGCONV_SIGNING_KEY') else 'unsigned'})")
    if not run.passed(fail_on):
        raise typer.Exit(1)


@app.command()
def assess(
    sources: list[Path] = SOURCES,
    target: str = typer.Option(..., help="e.g. azure-sql-database, rds-sqlserver, rds-oracle, aurora-postgresql"),
    dialect: str = typer.Option("auto"),
    out: Path = typer.Option(Path("migconv-assessment"), "--out", "-o"),
    formats: str = typer.Option("html,json,md", "--format", "-f"),
    project: str = typer.Option("Cloud compatibility assessment"),
) -> None:
    """Assess code for a target service without writing converted code (lift-and-shift readiness)."""
    from .convert import run_conversion
    from .report import write_reports

    if target not in TARGETS:
        raise typer.BadParameter(f"Unknown target {target}. Run `migconv targets`.")
    run = run_conversion(list(sources), target, None if dialect == "auto" else dialect, {}, False, project)
    write_reports(run, _formats(formats), out)
    _summary(run)
    console.print(f"  [dim]reports:[/] {out}")


@app.command("scan-app")
def scan_app_cmd(
    paths: list[Path] = typer.Argument(..., help="Application source folders (Java, Kotlin, C#, Python, MyBatis XML)"),
    dialect: str = typer.Option("auto", help="auto | tsql | oracle (the database the app talks to today)"),
    schema_map: list[str] = typer.Option([], "--map"),
    snake_case: bool = typer.Option(False),
    out: Path = typer.Option(Path("migconv-app"), "--out", "-o"),
    formats: str = typer.Option("html,json,md", "--format", "-f"),
) -> None:
    """Find SQL embedded in application code and suggest the converted statement."""
    from .appscan import scan_app
    from .convert import Run
    from .naming import Naming
    from .report import write_reports

    run = Run(project="Application SQL scan", source_dialect=dialect, target="postgres")
    run.app_sql = scan_app(list(paths), dialect, Naming(_maps(schema_map), snake_case))
    run.metadata = {"tool_version": __version__, "source_files": [], "target_label": TARGETS["postgres"]["label"],
                    "schema_map": _maps(schema_map), "snake_case": snake_case}
    write_reports(run, _formats(formats), out)
    t = Table(header_style="bold")
    for c in ("location", "status", "source", "suggested"):
        t.add_column(c)
    for o in run.app_sql:
        t.add_row(f"{Path(o.source_file).name}:{o.source_line}", o.status, o.source_text[:60], o.target_text[:60])
    console.print(t)
    console.print(f"  [dim]reports:[/] {out}")


@app.command()
def verify(
    cases: Path = typer.Argument(..., help="Equivalence test cases (YAML)"),
    only: str = typer.Option(None, help="Run cases whose name contains this text"),
    junit_out: Path = typer.Option(None, "--junit", help="Write JUnit XML here"),
) -> None:
    """Run each case on the source and the converted target and compare the outcome."""
    from .verify import junit, run_cases

    results = run_cases(cases, only)
    t = Table(header_style="bold")
    for c in ("case", "result", "detail"):
        t.add_column(c)
    for r in results:
        t.add_row(r.name, "[green]PASS[/]" if r.passed else "[red]FAIL[/]", r.detail[:100])
    console.print(t)
    if junit_out:
        junit_out.write_text(junit(results), encoding="utf-8")
    passed = sum(1 for r in results if r.passed)
    console.print(f"{passed}/{len(results)} equivalent")
    if passed != len(results):
        raise typer.Exit(1)


@app.command("verify-evidence")
def verify_evidence(folder: Path = typer.Argument(Path("migconv-out"))) -> None:
    """Check converted code and reports against the (signed) manifest."""
    from .evidence import KEY_ENV, verify

    problems = verify(folder, os.environ.get(KEY_ENV))
    for p in problems:
        console.print(f"[red]FAIL[/] {p}")
    if problems:
        raise typer.Exit(1)
    console.print(f"[green]OK evidence intact[/] {folder / 'manifest.json'}")


@app.command()
def targets() -> None:
    """List supported target services."""
    t = Table(header_style="bold")
    for c in ("target", "engine", "service"):
        t.add_column(c)
    for k, v in TARGETS.items():
        t.add_row(k, v["engine"], v["label"])
    console.print(t)


@app.command()
def rules(as_json: bool = typer.Option(False, "--json")) -> None:
    """List every rule id with severity, effort allowance and banking-risk flag."""
    if as_json:
        console.print_json(json.dumps({k: dict(zip(("severity", "minutes", "banking_risk", "meaning"), v, strict=False))
                                       for k, v in RULES.items()}))
        return
    t = Table(header_style="bold")
    for c in ("rule", "severity", "min", "bank", "meaning"):
        t.add_column(c)
    colors = {"error": "red", "warning": "yellow", "info": "blue"}
    for k, (sev, mins, bank, meaning) in RULES.items():
        t.add_row(k, f"[{colors[sev]}]{sev}[/]", str(mins), "yes" if bank else "", meaning)
    console.print(t)


def _summary(run) -> None:
    s = run.summary()
    color = "red" if "MANUAL" in run.verdict() else ("yellow" if "REVIEW" in run.verdict() else "green")
    console.print()
    console.print(f"[bold]{run.project}[/]  ({run.source_dialect} -> {run.metadata.get('target_label', run.target)})")
    console.print(f"[bold {color}]{run.verdict()}[/]   automated {s['automation_rate']}%   "
                  f"effort ~ {s['effort_hours']} h   banking-risk items {s['banking_risk_items']}")
    t = Table(header_style="bold", box=None)
    for c in ("object", "target", "status", "err", "warn", "compile"):
        t.add_column(c)
    for o in run.objects:
        e = sum(1 for i in o.issues if i.severity == "error")
        w = sum(1 for i in o.issues if i.severity == "warning")
        comp = "" if o.compiled is None else ("[green]ok[/]" if o.compiled else "[red]fail[/]")
        st = {"converted": "green", "converted, review": "yellow"}.get(o.status, "red")
        t.add_row(o.fqn, o.target_fqn, f"[{st}]{o.status}[/]", str(e), str(w), comp)
    console.print(t)
    if run.app_sql:
        console.print(f"  application SQL: {s['app_sql']} statement(s), {s['app_sql_changes']} need changes")


if __name__ == "__main__":  # pragma: no cover
    app()
