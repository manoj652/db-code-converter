"""Fold the agent's proposals, report and audit chain into the signed evidence manifest."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..evidence import reattest
from .audit import read_events, verify_chain
from .proposals import ProposalStore, summary

AUDIT_FILE = "agent/agent_audit.jsonl"


def attest(out: Path, metrics: dict[str, Any] | None = None) -> Path:
    audit = out / AUDIT_FILE
    events = read_events(audit)
    agent: dict[str, Any] = {
        "proposals": summary(ProposalStore(out)),
        "audit_log": AUDIT_FILE if audit.exists() else None,
        "audit_events": len(events),
        "audit_head": events[-1]["hash"] if events else None,
        "audit_chain_ok": not verify_chain(audit) if audit.exists() else None,
    }
    if metrics is not None:
        agent["metrics"] = metrics
    return reattest(out, {"agent": agent})
