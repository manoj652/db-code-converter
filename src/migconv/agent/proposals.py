"""Proposals and maker-checker approval.

The agent (the maker) can only write proposals: ``<out>/proposals/P-0001.json`` (metadata, guardrail
verdict, compile and equivalence results) plus ``P-0001.sql`` (the full replacement for one object).
A named human (the checker) applies one with ``migconv agent apply --approve P-0001 --approver NAME``.
That is a dry run unless ``--execute`` is given, and it refuses when:

* the proposal is not green (guardrails clean, compiles, equivalence passed, no TODO left);
* the approver is missing or is the maker;
* the proposal's SQL no longer matches its recorded SHA-256 (edited after review);
* the converted file changed since the proposal was made (stale base);
* the guardrails, re-run at approval time, find a breach.
"""

from __future__ import annotations

import difflib
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from . import guardrails
from .todos import find_todos

MACHINE_NAMES = {"agent", "claude", "mock", "model", "bot", "migconv"}


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class Proposal(BaseModel):
    id: str
    object: str
    kind: str
    target_fqn: str
    target_file: str
    base_sha256: str
    sql_sha256: str
    rationale: str
    attempt: int
    maker: str
    created_at: str
    status: str = "candidate"  # rejected | candidate | green | applied
    breaches: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)
    compiled: bool | None = None
    compile_error: str | None = None
    equivalence: dict[str, Any] = Field(default_factory=dict)
    approvals: list[dict[str, Any]] = Field(default_factory=list)


class ProposalStore:
    def __init__(self, out_dir: Path):
        self.out = Path(out_dir)
        self.dir = self.out / "proposals"
        self.dir.mkdir(parents=True, exist_ok=True)

    def _next_id(self) -> str:
        n = len(list(self.dir.glob("P-*.json"))) + 1
        return f"P-{n:04d}"

    def create(self, *, object: str, kind: str, target_fqn: str, target_file: str, base_sql: str, sql: str,
               rationale: str, attempt: int, maker: str) -> Proposal:
        p = Proposal(id=self._next_id(), object=object, kind=kind, target_fqn=target_fqn, target_file=target_file,
                     base_sha256=sha(base_sql), sql_sha256=sha(sql), rationale=rationale, attempt=attempt,
                     maker=maker, created_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))
        (self.dir / f"{p.id}.sql").write_text(sql, encoding="utf-8")
        self.save(p)
        return p

    def save(self, p: Proposal) -> None:
        (self.dir / f"{p.id}.json").write_text(p.model_dump_json(indent=2), encoding="utf-8")

    def get(self, pid: str) -> Proposal:
        path = self.dir / f"{pid}.json"
        if not path.exists():
            raise KeyError(f"No proposal {pid}")
        return Proposal.model_validate_json(path.read_text(encoding="utf-8"))

    def sql(self, p: Proposal) -> str:
        return (self.dir / f"{p.id}.sql").read_text(encoding="utf-8")

    def all(self) -> list[Proposal]:
        return [Proposal.model_validate_json(f.read_text(encoding="utf-8")) for f in sorted(self.dir.glob("P-*.json"))]

    def evaluate(self, p: Proposal) -> Proposal:
        """Green = guardrails clean, compiles, equivalence passed and no TODO block left."""
        sql = self.sql(p)
        base = _base_text(self.out / p.target_file)
        eq = p.equivalence.get("passed") if p.equivalence else None
        v = guardrails.check(p.target_fqn, p.kind, base, sql, equivalence_passed=eq)
        p.breaches, p.notes = v.breaches, v.notes
        if p.breaches:
            p.status = "rejected"
        elif p.compiled and eq and not find_todos(sql):
            p.status = "green"
        elif p.status != "applied":
            p.status = "candidate"
        self.save(p)
        return p

    def apply(self, pid: str, approver: str, execute: bool = False) -> dict[str, Any]:
        p = self.get(pid)
        sql = self.sql(p)
        target = self.out / p.target_file
        problems = []
        if p.status == "applied":
            problems.append(f"{pid} was already applied")
        elif p.status != "green":
            problems.append(f"{pid} is {p.status}, only green proposals can be approved")
        if not approver.strip():
            problems.append("an approver name is required")
        elif approver.strip().lower() in MACHINE_NAMES or approver.strip().lower() == p.maker.lower():
            problems.append("maker-checker: the approver must be a person other than the maker")
        if sha(sql) != p.sql_sha256:
            problems.append("the proposal SQL changed after it was made (hash mismatch)")
        if not target.exists():
            problems.append(f"{p.target_file} not found")
        elif sha(_base_text(target)) != p.base_sha256:
            problems.append(f"{p.target_file} changed since the proposal was made (stale base)")
        else:
            v = guardrails.check(p.target_fqn, p.kind, _base_text(target), sql, equivalence_passed=True)
            if v.breaches:
                problems.append("guardrails: " + "; ".join(v.breaches))
        diff = "".join(difflib.unified_diff(
            _base_text(target).splitlines(True) if target.exists() else [], sql.splitlines(True),
            fromfile=p.target_file, tofile=f"proposals/{pid}.sql", n=2))
        result = {"proposal": pid, "object": p.object, "approver": approver, "dry_run": not execute,
                  "problems": problems, "diff": diff, "applied": False}
        if problems or not execute:
            return result
        header = target.read_text(encoding="utf-8").split("\n", 1)[0]
        target.write_text(f"{header}\n-- Patched by approved proposal {pid} (approver: {approver})\n{sql.rstrip()}\n",
                          encoding="utf-8")
        approved = self.out / "converted" / "approved.sql"
        prior = approved.read_text(encoding="utf-8") if approved.exists() else \
            "-- Approved agent patches, in approval order. Deploy after deploy.sql.\n"
        approved.write_text(prior + f"\n-- {pid} {p.object} -> {p.target_fqn} (approver: {approver})\n{sql.rstrip()}\n",
                            encoding="utf-8")
        p.status = "applied"
        p.approvals.append({"approver": approver, "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                            "sql_sha256": p.sql_sha256})
        self.save(p)
        result["applied"] = True
        return result


def _base_text(path: Path) -> str:
    """Converted object text without the one-line 'Converted by' header."""
    text = path.read_text(encoding="utf-8")
    return text.split("\n", 1)[1] if text.startswith("-- Converted by migconv") else text


def summary(store: ProposalStore) -> list[dict[str, Any]]:
    return [json.loads(p.model_dump_json(include={"id", "object", "status", "attempt", "compiled", "breaches"}))
            for p in store.all()]
