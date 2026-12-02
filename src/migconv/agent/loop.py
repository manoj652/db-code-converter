"""The self-correcting conversion loop.

For every object in scope that still has MIGCONV-TODOs, error findings or a compile failure, the agent
gets its own episode: read the TODOs, learn the rule, propose a complete replacement, compile it, run
the equivalence cases, and fix what failed, until a proposal is green or the attempt budget runs
out. The harness, not the model, decides what "green" means and owns every side effect.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..convert import DEPLOY_ORDER, Run
from .audit import AuditLog
from .model import Model
from .proposals import ProposalStore
from .sandbox import Case, Sandbox
from .todos import find_todos
from .tools import Toolbox, to_json, tool_definitions

SYSTEM = """You are migconv's conversion agent for a bank migrating SQL Server / Oracle code to PostgreSQL.
You fix ONE database object per conversation: replace its fail-closed MIGCONV-TODO blocks (and resolve its
error-level findings) with PL/pgSQL that behaves exactly like the source.

Workflow: read_todos -> explain_rule for each rule -> convert_object -> propose_patch (the COMPLETE object
SQL) -> compile_check -> run_equivalence. If a check fails, read the error, fix the patch and propose again.
You have a small attempt budget; stop when a proposal is green or when no safe fix exists. If read_todos shows
the sandbox lacks something your fix needs (for example dblink), stop and say so instead of spending attempts.

You never edit files: proposals are reviewed and applied by a named person. Banking guardrails reject any
patch that touches another object, adds DDL, introduces floating-point types, adds dynamic SQL (except the
sanctioned dblink audit-logging pattern from explain_rule), or removes a business-rule RAISE EXCEPTION. Do
not try to work around them. When behaviour must change (for example Oracle ROWNUM before ORDER BY), say so
in the rationale. Finish with a short plain-text summary: what you changed, the proposal id, and anything a
reviewer must check."""


@dataclass
class Outcome:
    object: str
    outcome: str  # fixed | gave_up | budget_exhausted
    attempts: int
    proposal_id: str | None
    reason: str
    turns: int


@dataclass
class AgentResult:
    run_id: str
    model: str
    started_at: str
    sandbox: dict[str, Any] = field(default_factory=dict)
    outcomes: list[Outcome] = field(default_factory=list)

    def metrics(self, store: ProposalStore) -> dict[str, Any]:
        props = store.all()
        targeted = len(self.outcomes)
        fixed = sum(1 for o in self.outcomes if o.outcome == "fixed")
        return {
            "objects_targeted": targeted,
            "fixed_and_green": fixed,
            "fixed_and_green_rate": round(fixed / targeted, 3) if targeted else 1.0,
            "attempts": sum(o.attempts for o in self.outcomes),
            "proposals": len(props),
            "rejected_by_guardrails": sum(1 for p in props if p.breaches),
            "guardrail_breaches_green": sum(1 for p in props if p.breaches and p.status in ("green", "applied")),
        }


def run_agent(run: Run, out: Path, model: Model, sandbox: Sandbox | None = None, cases: list[Case] | None = None,
              scope: list[str] | None = None, max_attempts: int = 3, audit: AuditLog | None = None,
              progress=None) -> tuple[AgentResult, Toolbox]:
    run_id = uuid.uuid4().hex[:12]
    audit = audit or AuditLog(out / "agent" / "agent_audit.jsonl", run_id)
    audit.run_id = run_id
    store = ProposalStore(out)
    box = Toolbox(run, out, store, audit, model.name, sandbox, cases or [], scope or ["*"], max_attempts)
    result = AgentResult(run_id, model.name, datetime.now(timezone.utc).isoformat(timespec="seconds"))
    say = progress or (lambda _m: None)
    audit.log("run_started", model=model.name, max_attempts=max_attempts, scope=box.scope,
              objects=len(run.objects), cases=len(box.cases))
    if sandbox:
        base = [o.target_text for o in sorted(run.objects, key=lambda x: (DEPLOY_ORDER.get(x.kind, 9), x.target_fqn))
                if not find_todos(o.target_text)]
        result.sandbox = sandbox.prepare(base)
        audit.log("sandbox_prepared", **{k: v for k, v in result.sandbox.items() if k != "failed"},
                  failed=len(result.sandbox.get("failed", [])))
    targets = [o for o in run.objects if box.in_scope(o) and box.needs_work(o)]
    tools = tool_definitions()
    for o in targets:
        say(f"agent: {o.fqn}")
        result.outcomes.append(_episode(o.fqn, model, box, tools, max_attempts))
    audit.log("run_finished", metrics=result.metrics(store))
    return result, box


def _episode(fqn: str, model: Model, box: Toolbox, tools: list[dict[str, Any]], max_attempts: int) -> Outcome:
    o = box.obj(fqn)
    todos = find_todos(o.target_text)
    errors = sorted({i.rule for i in o.issues if i.severity == "error"})
    messages: list[dict[str, Any]] = [{"role": "user", "content": (
        f"Object: {o.fqn}\nKind: {o.kind}\nTarget: {o.target_fqn}\nStatus: {o.status}\n"
        f"MIGCONV-TODO blocks: {len(todos)} ({', '.join(t.rule for t in todos) or 'none'})\n"
        f"Error rules: {', '.join(errors) or 'none'}\nCompile: {o.compile_error or o.compiled}\n"
        f"Equivalence cases available: {len(box.cases_for(o))}\nAttempt budget: {max_attempts}\n"
        "Fix this object as described in your instructions.")}]
    max_turns = 6 + 4 * max_attempts
    final_text = ""
    for turn in range(1, max_turns + 1):
        reply = model.create(SYSTEM, messages, tools)
        box.audit.log("model_call", object=fqn, turn=turn, model=reply.model or model.name,
                      stop_reason=reply.stop_reason, usage=reply.usage, request_id=reply.request_id,
                      tool_calls=[t["name"] for t in reply.tool_uses()], text=reply.text()[:2000])
        messages.append({"role": "assistant", "content": reply.raw_content})
        uses = reply.tool_uses()
        if reply.stop_reason == "refusal":
            final_text = "The model declined this request."
            break
        if not uses:
            final_text = reply.text()
            break
        results = []
        for u in uses:
            res, err = box.call(u["name"], u.get("input") or {})
            results.append({"type": "tool_result", "tool_use_id": u["id"], "content": to_json(res),
                            **({"is_error": True} if err else {})})
        messages.append({"role": "user", "content": results})
    green = [p for p in box.store.all() if p.object == fqn and p.status == "green"]
    attempts = box.attempts.get(fqn, 0)
    if green:
        outcome, pid, reason = "fixed", green[-1].id, final_text or "green proposal ready for approval"
    elif attempts >= max_attempts:
        outcome, pid, reason = "budget_exhausted", None, final_text or f"no green proposal in {attempts} attempts"
    else:
        outcome, pid, reason = "gave_up", None, final_text or "the model stopped without a green proposal"
    if fqn not in box.reports and final_text:
        box.reports[fqn] = final_text
    box.audit.log("episode_finished", object=fqn, outcome=outcome, proposal_id=pid, attempts=attempts)
    return Outcome(fqn, outcome, attempts, pid, reason[:2000], turn)


def write_agent_report(result: AgentResult, box: Toolbox, out: Path) -> list[Path]:
    folder = out / "agent"
    folder.mkdir(parents=True, exist_ok=True)
    metrics = result.metrics(box.store)
    data = {"run_id": result.run_id, "model": result.model, "started_at": result.started_at,
            "sandbox": result.sandbox, "metrics": metrics, "outcomes": [asdict(o) for o in result.outcomes],
            "proposals": [p.model_dump() for p in box.store.all()], "summaries": box.reports}
    j = folder / "agent_report.json"
    j.write_text(json.dumps(data, indent=2, default=str), encoding="utf-8")
    lines = [f"# Conversion agent run {result.run_id}", "",
             f"Model `{result.model}` · {metrics['fixed_and_green']} of {metrics['objects_targeted']} objects fixed "
             f"and green · {metrics['attempts']} attempts · {metrics['rejected_by_guardrails']} proposals blocked by "
             f"guardrails · {metrics['guardrail_breaches_green']} guardrail breaches reached green", "",
             "| Object | Outcome | Attempts | Proposal | Reason |", "|---|---|---:|---|---|"]
    for o in result.outcomes:
        reason = o.reason.replace("\n", " ").replace("|", "\\|")[:160]
        lines.append(f"| `{o.object}` | {o.outcome} | {o.attempts} | {o.proposal_id or '-'} | {reason} |")
    green = [o for o in result.outcomes if o.proposal_id]
    if green:
        lines += ["", "Nothing has been applied. Review each green proposal, then:", ""]
        lines += [f"    migconv agent apply {out.as_posix()} --approve {o.proposal_id} --approver <your name> --execute"
                  for o in green]
    m = folder / "agent_report.md"
    m.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return [j, m]
