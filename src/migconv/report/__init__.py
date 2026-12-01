"""Report writers: HTML (migration team, change board), JSON (automation), Markdown (PRs), JUnit (CI)."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from xml.sax.saxutils import escape, quoteattr

from jinja2 import Environment, PackageLoader

from ..convert import Run
from ..issues import RULES, SEVERITY_RANK

DIALECTS = {"tsql": "SQL Server T-SQL", "oracle": "Oracle PL/SQL", "oracle+tsql": "SQL Server T-SQL + Oracle PL/SQL"}


def write_reports(run: Run, formats: list[str], out_dir: Path) -> list[Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    written = []
    for fmt in formats:
        if fmt == "html":
            p = out_dir / "report.html"
            p.write_text(render_html(run), encoding="utf-8")
        elif fmt == "json":
            p = out_dir / "report.json"
            p.write_text(json.dumps(run.to_dict(), indent=2, default=str), encoding="utf-8")
        elif fmt == "md":
            p = out_dir / "report.md"
            p.write_text(render_markdown(run), encoding="utf-8")
        elif fmt == "junit":
            p = out_dir / "junit.xml"
            p.write_text(render_junit(run), encoding="utf-8")
        else:
            raise ValueError(f"Unknown report format '{fmt}'")
        written.append(p)
    return written


def _items(run: Run) -> list[dict]:
    items = [i.to_dict() for o in run.all_items for i in o.issues]
    return sorted(items, key=lambda i: (-SEVERITY_RANK[i["severity"]], not i["banking_risk"], i["object"], i["line"] or 0))


def render_html(run: Run) -> str:
    env = Environment(loader=PackageLoader("migconv", "report/templates"), autoescape=True)
    d = run.to_dict()
    return env.get_template("report.html.j2").render(
        r=d, s=d["summary"], items=_items(run), rules=RULES,
        dialect_label=DIALECTS.get(run.source_dialect, run.source_dialect),
        generated=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        sources=[o.source_text for o in run.objects], targets=[o.target_text for o in run.objects],
        app_source=[o.source_text for o in run.app_sql], app_target=[o.target_text for o in run.app_sql],
    )


def render_markdown(run: Run, limit: int = 150) -> str:
    s = run.summary()
    icon = {"error": "🔴", "warning": "🟡", "info": "🔵"}
    lines = [
        f"# Code conversion: {run.project}",
        "",
        f"**{run.verdict()}** · {s['automation_rate']}% of objects converted automatically · "
        f"est. {s['effort_hours']} h of developer effort · {s['banking_risk_items']} banking-risk items",
        "",
        f"{DIALECTS.get(run.source_dialect, run.source_dialect)} → {run.metadata.get('target_label', run.target)}",
        "",
        "| Status | Objects |", "|---|---:|",
    ]
    lines += [f"| {k} | {v} |" for k, v in s["statuses"].items()]
    if s["compile_checked"]:
        lines += ["", f"Compiled on target: **{s['compiled']} / {s['compile_checked']}**"]
    lines += ["", "## Objects", "", "| Kind | Source | Target | Status | Errors | Warnings | Effort (min) |",
              "|---|---|---|---|---:|---:|---:|"]
    for o in run.objects:
        e = sum(1 for i in o.issues if i.severity == "error")
        w = sum(1 for i in o.issues if i.severity == "warning")
        lines.append(f"| {o.kind} | `{o.fqn}` | `{o.target_fqn}` | {o.status} | {e} | {w} | {o.effort_minutes} |")
    items = [i for i in _items(run) if i["severity"] != "info"]
    lines += ["", f"## Action items ({len(items)})", "", "| | Rule | Object | Line | Action item |", "|---|---|---|---:|---|"]
    for i in items[:limit]:
        bank = " 🏦" if i["banking_risk"] else ""
        msg = i["message"].replace("|", "\\|")
        lines.append(f"| {icon[i['severity']]}{bank} | `{i['rule']}` | `{i['object']}` | {i['line'] or ''} | {msg} |")
    if len(items) > limit:
        lines.append(f"\n_…and {len(items) - limit} more in report.json_")
    return "\n".join(lines) + "\n"


def render_junit(run: Run) -> str:
    cases, failures = [], 0
    for o in run.all_items:
        bad = [i for i in o.issues if i.severity == "error"]
        body = ""
        if bad or o.compiled is False:
            failures += 1
            text = "\n".join(f"[{i.rule}] line {i.line}: {i.message}" for i in bad)
            if o.compiled is False:
                text += f"\ncompile: {o.compile_error}"
            body = f"<failure message={quoteattr(f'{len(bad)} manual action(s)')}>{escape(text)}</failure>"
        warn = [i for i in o.issues if i.severity == "warning"]
        if warn:
            body += "<system-out>" + escape("\n".join(f"[{i.rule}] {i.message}" for i in warn)) + "</system-out>"
        name = o.fqn if o.kind != "app-sql" else f"{o.source_file}:{o.source_line}"
        cases.append(f'  <testcase classname="migconv.{o.kind}" name={quoteattr(name)}>{body}</testcase>')
    return (f'<?xml version="1.0" encoding="UTF-8"?>\n<testsuite name="code-conversion" tests="{len(cases)}" '
            f'failures="{failures}" errors="0">\n' + "\n".join(cases) + "\n</testsuite>\n")
