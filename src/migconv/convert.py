"""Conversion run: load sources, convert per dialect, assess, write deployable output."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import __version__
from .assess import TARGETS, assess_objects
from .issues import ConvertedObject
from .naming import Naming
from .objects import SourceObject, load_sources
from .plsql import PlsqlConverter
from .tsql import TsqlConverter

DEPLOY_ORDER = {"package": 0, "function": 1, "procedure": 2, "view": 3, "trigger": 4}


@dataclass
class Run:
    project: str
    source_dialect: str
    target: str
    objects: list[ConvertedObject] = field(default_factory=list)
    app_sql: list[ConvertedObject] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def all_items(self) -> list[ConvertedObject]:
        return self.objects + self.app_sql

    def counts(self) -> dict[str, int]:
        out = {"error": 0, "warning": 0, "info": 0}
        for o in self.all_items:
            for i in o.issues:
                out[i.severity] += 1
        return out

    def summary(self) -> dict[str, Any]:
        objs = self.objects
        statuses = {s: sum(1 for o in objs if o.status == s)
                    for s in ("converted", "converted, review", "needs manual work", "does not compile")}
        automated = statuses["converted"] + statuses["converted, review"]
        compiled = [o for o in objs if o.compiled is not None]
        effort = sum(o.effort_minutes for o in self.all_items)
        risk = sum(1 for o in self.all_items for i in o.issues if i.banking_risk and i.severity != "info")
        return {
            "objects": len(objs),
            "statuses": statuses,
            "automation_rate": round(100 * automated / len(objs)) if objs else 100,
            "compiled": sum(1 for o in compiled if o.compiled),
            "compile_checked": len(compiled),
            "effort_hours": round(effort / 60, 1),
            "banking_risk_items": risk,
            "counts": self.counts(),
            "app_sql": len(self.app_sql),
            "app_sql_changes": sum(1 for o in self.app_sql if o.issues and any(i.rule != "MC-APP-SQL-OK"
                                                                                 for i in o.issues)),
        }

    def verdict(self) -> str:
        s = self.summary()
        if s["statuses"]["needs manual work"] or s["statuses"]["does not compile"]:
            return "MANUAL WORK REQUIRED"
        if s["counts"]["warning"]:
            return "CONVERTED, REVIEW REQUIRED"
        return "CONVERTED"

    def passed(self, fail_on: str = "error") -> bool:
        if fail_on == "never":
            return True
        rank = {"error": 3, "warning": 2, "info": 1}[fail_on]
        bad = [i for o in self.all_items for i in o.issues if {"error": 3, "warning": 2, "info": 1}[i.severity] >= rank]
        return not bad and all(o.compiled is not False and not o.todo_count for o in self.objects)

    def to_dict(self) -> dict[str, Any]:
        return {
            "project": self.project, "source_dialect": self.source_dialect, "target": self.target,
            "verdict": self.verdict(), "summary": self.summary(), "metadata": self.metadata,
            "objects": [o.to_dict() for o in self.objects],
            "app_sql": [o.to_dict() for o in self.app_sql],
        }


def convert_sources(sources: list[SourceObject], target: str, naming: Naming) -> list[ConvertedObject]:
    """Convert to a PostgreSQL target, or assess only for a same-engine cloud target."""
    out: list[ConvertedObject] = []
    tsql = [s for s in sources if s.dialect == "tsql"]
    ora = [s for s in sources if s.dialect == "oracle"]
    if TARGETS[target]["engine"] == "postgres":
        conv = TsqlConverter(naming)
        for o in [conv.convert(s) for s in tsql if s.kind != "type"]:
            o.dialect = "tsql"
            out.append(o)
        for o in PlsqlConverter(naming).convert_all([s for s in ora if s.kind != "type"]):
            o.dialect = "oracle"
            out.append(o)
    else:  # lift-and-shift to a managed service of the same engine: assessment only
        for s in sources:
            o = ConvertedObject(s.kind, s.schema, s.name, s.file, s.line, s.text, s.schema, s.name, s.text)
            o.dialect = s.dialect
            out.append(o)
    assess_objects(out, target)
    return out


def run_conversion(paths: list[Path], target: str = "postgres", dialect: str | None = None,
                   schema_map: dict[str, str] | None = None, snake_case: bool = False,
                   project: str = "Database code conversion") -> Run:
    t0 = time.perf_counter()
    sources = load_sources(paths, dialect)
    naming = Naming(schema_map, snake_case)
    objs = convert_sources(sources, target, naming)
    dialects = sorted({s.dialect for s in sources}) or [dialect or "unknown"]
    run = Run(project=project, source_dialect="+".join(dialects), target=target, objects=objs)
    run.metadata = {
        "tool_version": __version__,
        "inputs": [str(p) for p in paths],
        "source_files": sorted({s.file for s in sources}),
        "target_label": TARGETS[target]["label"],
        "schema_map": schema_map or {},
        "snake_case": snake_case,
        "duration_s": round(time.perf_counter() - t0, 2),
    }
    return run


def write_code(run: Run, out_dir: Path) -> list[Path]:
    """objects/<schema>/<name>.sql, deploy.sql (objects without TODO blocks, in dependency order), todo.sql."""
    code = out_dir / "converted"
    written: list[Path] = []
    deploy, todo = [], []
    if TARGETS[run.target]["engine"] != "postgres":
        return written
    for o in sorted(run.objects, key=lambda x: (DEPLOY_ORDER.get(x.kind, 9), x.target_fqn)):
        folder = code / (o.target_name if o.kind == "package" else (o.target_schema or "public"))
        folder.mkdir(parents=True, exist_ok=True)
        name = "_package" if o.kind == "package" else o.target_name.strip('"')
        p = folder / f"{name}.sql"
        header = f"-- Converted by migconv {__version__} from {o.fqn} ({o.kind}, {Path(o.source_file).name}:{o.source_line})\n"
        p.write_text(header + o.target_text.rstrip() + "\n", encoding="utf-8")
        written.append(p)
        (todo if "MIGCONV-TODO [" in o.target_text else deploy).append(f"-- {o.fqn} -> {o.target_fqn}\n{o.target_text.rstrip()}\n")
    (code / "deploy.sql").write_text(
        "-- Objects converted without TODO blocks, in dependency order. Review warnings before production.\n"
        "BEGIN;\n\n" + "\n".join(deploy) + "\nCOMMIT;\n", encoding="utf-8")
    (code / "todo.sql").write_text(
        "-- Objects that still contain MIGCONV-TODO blocks (they raise if the unconverted path runs).\n\n"
        + "\n".join(todo), encoding="utf-8")
    return [*written, code / "deploy.sql", code / "todo.sql"]
