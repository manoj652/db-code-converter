"""Evidence manifest: which source files were converted into which output, by whom, with what result.

SHA-256 of every source and output file, optionally HMAC-SHA256 signed (MIGCONV_SIGNING_KEY), so a
change board can trust that the reviewed code is the code that gets deployed.
"""

from __future__ import annotations

import getpass
import hashlib
import hmac
import json
import os
import socket
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import __version__
from .convert import Run

MANIFEST = "manifest.json"
KEY_ENV = "MIGCONV_SIGNING_KEY"


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _canonical(d: dict[str, Any]) -> bytes:
    return json.dumps(d, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")


def write_manifest(run: Run, out_dir: Path, outputs: list[Path], record_operator: bool = True) -> Path:
    files = []
    for p in sorted(set(outputs), key=str):
        files.append({"path": p.relative_to(out_dir).as_posix(), "sha256": _sha256(p), "bytes": p.stat().st_size})
    sources = [{"path": f, "sha256": _sha256(Path(f))} for f in run.metadata.get("source_files", []) if Path(f).exists()]
    body: dict[str, Any] = {
        "schema": "migconv-evidence/1",
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "tool": f"migconv {__version__}",
        "operator": getpass.getuser() if record_operator else None,
        "host": socket.gethostname() if record_operator else None,
        "project": run.project,
        "target": run.target,
        "verdict": run.verdict(),
        "summary": run.summary(),
        "sources": sources,
        "files": files,
    }
    key = os.environ.get(KEY_ENV)
    body["signature"] = ({"alg": "HMAC-SHA256", "key_env": KEY_ENV,
                          "value": hmac.new(key.encode(), _canonical(body), hashlib.sha256).hexdigest()}
                         if key else None)
    path = out_dir / MANIFEST
    path.write_text(json.dumps(body, indent=2, default=str), encoding="utf-8")
    return path


def verify(out_dir: Path, key: str | None = None) -> list[str]:
    path = out_dir / MANIFEST
    if not path.exists():
        return [f"{path} not found"]
    body = json.loads(path.read_text(encoding="utf-8"))
    problems = []
    for f in body.get("files", []):
        p = out_dir / f["path"]
        if not p.exists():
            problems.append(f"missing file: {f['path']}")
        elif _sha256(p) != f["sha256"]:
            problems.append(f"modified file: {f['path']}")
    sig = body.pop("signature", None)
    if sig:
        if not key:
            problems.append(f"manifest is signed; set {sig.get('key_env')} to verify the signature")
        elif not hmac.compare_digest(sig["value"], hmac.new(key.encode(), _canonical(body), hashlib.sha256).hexdigest()):
            problems.append("signature mismatch: manifest was altered or the key is wrong")
    return problems
