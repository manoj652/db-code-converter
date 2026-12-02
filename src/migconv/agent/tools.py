"""The agent's tools: typed (pydantic), allow-listed, audited, and read-only except for proposals.

No tool writes converted code, touches files outside ``<out>/proposals`` and ``<out>/agent``, or runs
SQL anywhere but the disposable sandbox (inside transactions that are rolled back).
"""

from __future__ import annotations

import fnmatch
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ..convert import Run
from ..issues import ConvertedObject
from .audit import AuditLog
from .proposals import ProposalStore, _base_text, sha
from .recipes import explain
from .sandbox import Case, Sandbox
from .todos import find_todos


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ListObjects(_In):
    status: str = Field("needs_work", description="needs_work | all")


class ObjectRef(_In):
    object: str = Field(..., description="Source object name, e.g. dbo.usp_EndOfDay", max_length=200)


class ExplainRule(_In):
    rule_id: str = Field(..., pattern=r"^MC-[A-Z0-9-]+$")


class ProposePatch(_In):
    object: str = Field(..., max_length=200)
    sql: str = Field(..., min_length=1, max_length=200_000,
                     description="The COMPLETE replacement PL/pgSQL for this one object")
    rationale: str = Field(..., min_length=10, max_length=4000)


class ProposalRef(_In):
    proposal_id: str = Field(..., pattern=r"^P-\d{4}$")


class WriteReport(_In):
    object: str = Field(..., max_length=200)
    summary: str = Field(..., min_length=1, max_length=8000)


SCHEMAS: dict[str, tuple[type[_In], str]] = {
    "list_objects": (ListObjects, "List converted objects; needs_work = objects with MIGCONV-TODOs, error findings "
                                  "or compile failures."),
    "convert_object": (ObjectRef, "The converted PL/pgSQL for one object (the base every patch replaces)."),
    "read_todos": (ObjectRef, "The MIGCONV-TODO blocks (rule, message, unconverted source) and blocking error "
                              "rules of one object, plus the naming map."),
    "explain_rule": (ExplainRule, "What a rule means and the recommended, guard-rail-compliant fix."),
    "propose_patch": (ProposePatch, "Propose the complete replacement SQL for one object. Checked against the "
                                    "banking guardrails and written as a proposal; never applied."),
    "compile_check": (ProposalRef, "Compile a proposal on the sandbox PostgreSQL (rolled back)."),
    "run_equivalence": (ProposalRef, "Run the object's equivalence cases against a proposal (rolled back)."),
    "write_report": (WriteReport, "Record your final summary for one object in the agent report."),
}


def tool_definitions() -> list[dict[str, Any]]:
    out = []
    for name, (model, desc) in SCHEMAS.items():
        schema = model.model_json_schema()
        props = {k: {kk: vv for kk, vv in v.items() if kk in ("type", "description", "pattern")}
                 for k, v in schema.get("properties", {}).items()}
        out.append({"name": name, "description": desc, "strict": True,
                    "input_schema": {"type": "object", "properties": props, "required": list(props),
                                     "additionalProperties": False}})
    return out


@dataclass
class Toolbox:
    run: Run
    out: Path
    store: ProposalStore
    audit: AuditLog
    maker: str
    sandbox: Sandbox | None = None
    cases: list[Case] = field(default_factory=list)
    scope: list[str] = field(default_factory=lambda: ["*"])
    max_attempts: int = 3
    attempts: dict[str, int] = field(default_factory=dict)
    reports: dict[str, str] = field(default_factory=dict)
    calls: int = 0

    # ------------------------------------------------------------------ helpers
    def obj(self, name: str) -> ConvertedObject:
        key = name.strip().lower()
        for o in self.run.objects:
            if o.fqn.lower() == key or o.target_fqn.lower() == key:
                return o
        raise KeyError(f"Unknown object {name}")

    def in_scope(self, o: ConvertedObject) -> bool:
        return any(fnmatch.fnmatch(o.fqn.lower(), p.lower()) for p in self.scope)

    @staticmethod
    def needs_work(o: ConvertedObject) -> bool:
        return o.kind != "package" and (bool(find_todos(o.target_text)) or o.compiled is False or
                                         any(i.severity == "error" for i in o.issues))

    def target_file(self, o: ConvertedObject) -> str:
        folder = o.target_name if o.kind == "package" else (o.target_schema or "public")
        return f"converted/{folder}/{o.target_name.strip(chr(34))}.sql"

    def base(self, o: ConvertedObject) -> str:
        path = self.out / self.target_file(o)
        return _base_text(path) if path.exists() else o.target_text.rstrip() + "\n"

    def cases_for(self, o: ConvertedObject) -> list[Case]:
        keys = {o.fqn.lower(), o.target_fqn.lower()}
        return [c for c in self.cases if c.object in keys]

    # ------------------------------------------------------------------ dispatch
    def call(self, name: str, raw: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        """Run one tool. Returns (result, is_error). Unknown tools and invalid input never run."""
        self.calls += 1
        if name not in SCHEMAS:
            result, err = {"error": f"tool '{name}' is not on the allow-list"}, True
        else:
            try:
                args = SCHEMAS[name][0].model_validate(raw)
                result, err = getattr(self, f"t_{name}")(args), False
                if result.get("error"):
                    err = True
            except ValidationError as e:
                result, err = {"error": f"invalid input: {e.errors()[0]['msg']} at {e.errors()[0]['loc']}"}, True
            except KeyError as e:
                result, err = {"error": str(e).strip("'\"")}, True
        logged_input = {k: (f"<{len(v)} chars sha256={sha(v)[:16]}>" if k == "sql" else v) for k, v in raw.items()} \
            if isinstance(raw, dict) else raw
        self.audit.log("tool_call", tool=name, input=logged_input, is_error=err,
                       result={k: v for k, v in result.items() if k not in ("sql",)})
        return result, err

    # ------------------------------------------------------------------ tools
    def t_list_objects(self, a: ListObjects) -> dict[str, Any]:
        objs = [o for o in self.run.objects if self.in_scope(o) and (a.status == "all" or self.needs_work(o))]
        return {"objects": [{"object": o.fqn, "target": o.target_fqn, "kind": o.kind, "status": o.status,
                             "todos": len(find_todos(o.target_text)), "compiled": o.compiled,
                             "error_rules": sorted({i.rule for i in o.issues if i.severity == "error"}),
                             "equivalence_cases": len(self.cases_for(o))} for o in objs]}

    def t_convert_object(self, a: ObjectRef) -> dict[str, Any]:
        o = self.obj(a.object)
        return {"object": o.fqn, "target": o.target_fqn, "kind": o.kind, "sql": self.base(o)}

    def t_read_todos(self, a: ObjectRef) -> dict[str, Any]:
        o = self.obj(a.object)
        todos = find_todos(o.target_text)
        rules_in_todos = {t.rule for t in todos}
        blocking = sorted({i.rule for i in o.issues if i.severity == "error"} - rules_in_todos)
        md = self.run.metadata
        return {"object": o.fqn, "target_fqn": o.target_fqn, "kind": o.kind, "dialect": o.dialect,
                "todos": [t.to_dict() for t in todos], "blocking_rules": blocking,
                "compile_error": o.compile_error,
                "naming": {"schema_map": md.get("schema_map", {}), "snake_case": md.get("snake_case", False)},
                "equivalence_cases": [c.name for c in self.cases_for(o)],
                "sandbox": {"available": self.sandbox is not None,
                            "dblink": bool(self.sandbox and self.sandbox.dblink)}}

    def t_explain_rule(self, a: ExplainRule) -> dict[str, Any]:
        return explain(a.rule_id)

    def t_propose_patch(self, a: ProposePatch) -> dict[str, Any]:
        o = self.obj(a.object)
        if not self.in_scope(o):
            return {"error": f"{o.fqn} is outside the agent's scope ({', '.join(self.scope)})"}
        used = self.attempts.get(o.fqn, 0)
        if used >= self.max_attempts:
            return {"error": f"attempt budget exhausted ({self.max_attempts}) for {o.fqn}: stop and explain why"}
        self.attempts[o.fqn] = used + 1
        p = self.store.create(object=o.fqn, kind=o.kind, target_fqn=o.target_fqn, target_file=self.target_file(o),
                              base_sql=self.base(o), sql=a.sql, rationale=a.rationale, attempt=used + 1,
                              maker=self.maker)
        p = self.store.evaluate(p)
        return {"proposal_id": p.id, "status": p.status, "attempt": p.attempt, "breaches": p.breaches,
                "notes": p.notes, "remaining_todos": len(find_todos(a.sql)),
                "next": "fix the breaches and propose again" if p.breaches else "compile_check, then run_equivalence"}

    def t_compile_check(self, a: ProposalRef) -> dict[str, Any]:
        p = self.store.get(a.proposal_id)
        if p.status == "rejected":
            return {"error": f"{p.id} was rejected by the guardrails: {p.breaches}"}
        if not self.sandbox:
            return {"proposal_id": p.id, "compiled": None, "error": "no sandbox database (--sandbox-dsn)"}
        ok, err = self.sandbox.compile(self.store.sql(p))
        p.compiled, p.compile_error = ok, err
        self.store.save(p)
        p = self.store.evaluate(p)
        return {"proposal_id": p.id, "compiled": ok, "error": err, "status": p.status}

    def t_run_equivalence(self, a: ProposalRef) -> dict[str, Any]:
        p = self.store.get(a.proposal_id)
        o = self.obj(p.object)
        if p.status == "rejected":
            return {"error": f"{p.id} was rejected by the guardrails: {p.breaches}"}
        if not p.compiled:
            return {"error": f"{p.id} has not compiled yet: run compile_check first"}
        cases = self.cases_for(o)
        if not cases:
            return {"proposal_id": p.id, "passed": False, "cases": 0,
                    "error": f"no equivalence case for {o.fqn}: it cannot be proven, so it cannot go green"}
        res = self.sandbox.run_cases(self.store.sql(p), cases)
        p.equivalence = res
        self.store.save(p)
        p = self.store.evaluate(p)
        return {"proposal_id": p.id, **res, "status": p.status, "breaches": p.breaches}

    def t_write_report(self, a: WriteReport) -> dict[str, Any]:
        o = self.obj(a.object)
        self.reports[o.fqn] = a.summary
        return {"recorded": True}


def to_json(result: dict[str, Any]) -> str:
    return json.dumps(result, default=str)[:20000]
