"""Append-only, hash-chained audit log of every model call, tool call, approval and result.

Each line of ``agent_audit.jsonl`` is one event with the run id, a sequence number, a timestamp,
and ``prev`` / ``hash``: the SHA-256 of the previous event and of this one. Editing, removing or
reordering any line breaks the chain, which ``verify_chain`` (and ``migconv agent audit``) reports.
The file is only ever opened in append mode. Long digit runs and e-mail addresses are masked
before anything is written.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

GENESIS = "0" * 64
_SENSITIVE = re.compile(r"\b\d{9,19}\b|[\w.+-]+@[\w-]+\.[\w.]+")


def _scrub(value: Any) -> tuple[Any, int]:
    if isinstance(value, str):
        out, n = _SENSITIVE.subn("[masked]", value)
        return out, n
    if isinstance(value, dict):
        total, out = 0, {}
        for k, v in value.items():
            out[k], n = _scrub(v)
            total += n
        return out, total
    if isinstance(value, (list, tuple)):
        total, items = 0, []
        for v in value:
            v2, n = _scrub(v)
            items.append(v2)
            total += n
        return items, total
    return value, 0


def canonical(d: dict[str, Any]) -> str:
    return json.dumps(d, sort_keys=True, separators=(",", ":"), default=str, ensure_ascii=False)


def _last_hash(path: Path) -> str:
    if not path.exists() or path.stat().st_size == 0:
        return GENESIS
    with path.open("rb") as f:
        f.seek(0, os.SEEK_END)
        size = f.tell()
        f.seek(max(0, size - (1 << 16)))
        lines = f.read().splitlines()
    for raw in reversed(lines):
        if raw.strip():
            return json.loads(raw)["hash"]
    return GENESIS


class AuditLog:
    def __init__(self, path: str | Path, run_id: str):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.run_id = run_id
        self.seq = 0
        self._prev = _last_hash(self.path)

    def log(self, kind: str, **data: Any) -> dict[str, Any]:
        self.seq += 1
        data, masked = _scrub(data)
        if masked:
            data["masked"] = masked
        event = {"run_id": self.run_id, "seq": self.seq,
                 "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                 "kind": kind, **data, "prev": self._prev}
        event["hash"] = hashlib.sha256(canonical(event).encode("utf-8")).hexdigest()
        with self.path.open("a", encoding="utf-8") as f:
            f.write(canonical(event) + "\n")
        self._prev = event["hash"]
        return event


def read_events(path: str | Path, run_id: str | None = None) -> list[dict[str, Any]]:
    p = Path(path)
    if not p.exists():
        return []
    events = [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines() if line.strip()]
    return [e for e in events if run_id is None or e.get("run_id") == run_id]


def verify_chain(path: str | Path) -> list[str]:
    """Empty list = every line is intact and chained to the one before it."""
    p = Path(path)
    if not p.exists():
        return [f"{p} not found"]
    problems, prev = [], GENESIS
    for n, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            e = json.loads(line)
        except json.JSONDecodeError:
            problems.append(f"line {n}: not JSON")
            continue
        h = e.pop("hash", None)
        if e.get("prev") != prev:
            problems.append(f"line {n}: chain broken (a line before it was edited, removed or reordered)")
        if hashlib.sha256(canonical(e).encode("utf-8")).hexdigest() != h:
            problems.append(f"line {n}: content does not match its hash (edited)")
        prev = h or ""
    return problems
