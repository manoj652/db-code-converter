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


# --------------------------------------------------------------------------- agent
agent_app = typer.Typer(no_args_is_help=True, help="Conversion agent: Claude fixes MIGCONV-TODOs as proposals; "
                                                   "a named person approves them.")
app.add_typer(agent_app, name="agent")


@agent_app.command("run")
def agent_run(
    sources: list[Path] = typer.Argument(None, help="Source files or folders (default: the --watch folder)"),
    out: Path = typer.Option(Path("migconv-out"), "--out", "-o"),
    target: str = typer.Option("postgres", help="Target service, see `migconv targets`"),
    dialect: str = typer.Option("auto", help="auto | tsql | oracle"),
    schema_map: list[str] = typer.Option([], "--map", help="Schema mapping, e.g. --map dbo=core"),
    snake_case: bool = typer.Option(False, help="CamelCase -> snake_case identifiers"),
    offline: bool = typer.Option(False, "--offline", help="Scripted mock model: deterministic, no API key"),
    model: str = typer.Option(None, help="Claude model id (default: MIGCONV_AGENT_MODEL or claude-opus-5-5)"),
    sandbox_dsn: str = typer.Option(None, envvar="MIGCONV_SANDBOX_DSN",
                                    help="THROWAWAY PostgreSQL for compile and equivalence checks (it is reset)"),
    schema_sql: Path = typer.Option(None, help="Target table DDL, loaded into the sandbox"),
    setup_sql: Path = typer.Option(None, help="Test data, loaded into the sandbox"),
    cases: Path = typer.Option(None, help="Equivalence cases YAML (no passing case = never green)"),
    scope: list[str] = typer.Option(["*"], "--scope", help="Objects the agent may touch (glob, repeatable)"),
    max_attempts: int = typer.Option(3, min=1, max=10, help="Proposals per object before giving up"),
    watch_dir: Path = typer.Option(None, "--watch", help="Re-run whenever SQL files in this folder change"),
    interval: float = typer.Option(5.0, help="--watch polling interval, seconds"),
    max_cycles: int = typer.Option(None, help="--watch: stop after this many cycles"),
    project: str = typer.Option("Database code conversion"),
) -> None:
    """Convert, then let the agent propose fixes for every object with TODOs, errors or compile failures."""
    from .agent.evidence import attest
    from .agent.loop import run_agent, write_agent_report
    from .agent.model import ClaudeModel, MockModel
    from .agent.sandbox import Sandbox, load_cases
    from .agent.watch import watch
    from .convert import run_conversion, write_code
    from .evidence import write_manifest
    from .report import write_reports

    if target not in TARGETS:
        raise typer.BadParameter(f"Unknown target {target}. Run `migconv targets`.")
    paths = list(sources or []) or ([watch_dir] if watch_dir else [])
    if not paths:
        raise typer.BadParameter("give source files/folders or --watch DIR")
    maps = _maps(schema_map)
    case_list = load_cases(cases)
    breaches = 0

    def cycle(n: int) -> None:
        nonlocal breaches
        if watch_dir:
            console.print(f"[bold]cycle {n}[/]  sources changed in {watch_dir}")
        run = run_conversion(paths, target, None if dialect == "auto" else dialect, maps, snake_case, project)
        files = write_code(run, out)
        files += write_reports(run, ["html", "json", "md"], out)
        write_manifest(run, out, files)
        llm = MockModel() if offline else ClaudeModel(model)
        sandbox = Sandbox(sandbox_dsn, schema_sql, setup_sql) if sandbox_dsn else None
        result, box = run_agent(run, out, llm, sandbox, case_list, scope, max_attempts,
                                progress=lambda m: console.print(f"  [dim]{m}[/]"))
        write_agent_report(result, box, out)
        metrics = result.metrics(box.store)
        attest(out, metrics)
        breaches += metrics["guardrail_breaches_green"]
        _agent_summary(result, metrics, out)

    if watch_dir:
        watch(watch_dir, cycle, interval, max_cycles)
    else:
        cycle(1)
    if breaches:
        raise typer.Exit(1)


def _agent_summary(result, metrics: dict, out: Path) -> None:
    console.print()
    console.print(f"[bold]agent run {result.run_id}[/]  model {result.model}  "
                  f"fixed and green {metrics['fixed_and_green']}/{metrics['objects_targeted']}  "
                  f"attempts {metrics['attempts']}  blocked by guardrails {metrics['rejected_by_guardrails']}  "
                  f"breaches reaching green {metrics['guardrail_breaches_green']}")
    t = Table(header_style="bold", box=None)
    for c in ("object", "outcome", "attempts", "proposal"):
        t.add_column(c)
    for o in result.outcomes:
        color = "green" if o.outcome == "fixed" else "yellow"
        t.add_row(o.object, f"[{color}]{o.outcome}[/]", str(o.attempts), o.proposal_id or "-")
    console.print(t)
    console.print(f"  [dim]report:[/] {out / 'agent' / 'agent_report.md'}  [dim]proposals:[/] {out / 'proposals'}"
                  "  [dim]nothing is applied until a person approves it[/]")


@agent_app.command("apply")
def agent_apply(
    out: Path = typer.Argument(Path("migconv-out")),
    approve: str = typer.Option(..., "--approve", help="Proposal id, e.g. P-0002"),
    approver: str = typer.Option(..., "--approver", help="Your name (must not be the maker)"),
    execute: bool = typer.Option(False, "--execute", help="Write the change (default: dry run, show the diff)"),
) -> None:
    """Maker-checker approval of one green proposal (dry run unless --execute)."""
    import uuid

    from .agent.audit import AuditLog
    from .agent.evidence import AUDIT_FILE, attest
    from .agent.proposals import ProposalStore

    store = ProposalStore(out)
    try:
        res = store.apply(approve, approver, execute)
    except KeyError as e:
        console.print(f"[red]{str(e).strip(chr(39))}[/]")
        raise typer.Exit(2) from None
    AuditLog(out / AUDIT_FILE, "approval-" + uuid.uuid4().hex[:8]).log(
        "approval", proposal=approve, approver=approver, execute=execute, applied=res["applied"],
        problems=res["problems"])
    console.print(res["diff"] or "(no diff)", markup=False, highlight=False)
    attest(out)
    if res["problems"]:
        for p in res["problems"]:
            console.print(f"[red]refused:[/] {p}")
        raise typer.Exit(1)
    if res["applied"]:
        console.print(f"[green]applied[/] {approve} ({res['object']}), approved by {approver}; "
                      "also appended to converted/approved.sql")
    else:
        console.print(f"[yellow]dry run[/]: {approve} can be applied. Re-run with --execute to write it.")


@agent_app.command("proposals")
def agent_proposals(out: Path = typer.Argument(Path("migconv-out"))) -> None:
    """List proposals and their status."""
    from .agent.proposals import ProposalStore

    t = Table(header_style="bold", box=None)
    for c in ("id", "object", "attempt", "status", "compiled", "equivalence", "breaches"):
        t.add_column(c)
    for p in ProposalStore(out).all():
        eq = p.equivalence
        t.add_row(p.id, p.object, str(p.attempt), p.status, str(p.compiled),
                  f"{eq.get('passed_cases', 0)}/{eq.get('cases', 0)}" if eq else "-", "; ".join(p.breaches))
    console.print(t)


@agent_app.command("audit")
def agent_audit(out: Path = typer.Argument(Path("migconv-out"))) -> None:
    """Verify the hash-chained agent audit log and summarise it."""
    from collections import Counter

    from .agent.audit import read_events, verify_chain
    from .agent.evidence import AUDIT_FILE

    path = out / AUDIT_FILE
    problems = verify_chain(path)
    events = read_events(path)
    kinds = Counter(e["kind"] for e in events)
    console.print(f"{len(events)} events: " + ", ".join(f"{k} {v}" for k, v in sorted(kinds.items())))
    if problems:
        for p in problems:
            console.print(f"[red]{p}[/]")
        raise typer.Exit(1)
    console.print("[green]audit chain intact[/]")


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
