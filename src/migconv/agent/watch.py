"""`migconv agent run --watch DIR`: re-run conversion and the agent whenever a source drop changes.

Polling (no extra dependency): every ``interval`` seconds the SQL files under the watched folder are
fingerprinted (path, size, mtime, SHA-256); any change starts a new cycle. ``max_cycles`` bounds it for
tests and one-shot CI use.
"""

from __future__ import annotations

import hashlib
import time
from collections.abc import Callable
from pathlib import Path

SQL_SUFFIXES = {".sql", ".pks", ".pkb", ".prc", ".fnc", ".trg", ".vw", ".pls"}


def fingerprint(folder: Path) -> str:
    h = hashlib.sha256()
    for p in sorted(Path(folder).rglob("*")):
        if p.is_file() and p.suffix.lower() in SQL_SUFFIXES:
            h.update(p.relative_to(folder).as_posix().encode())
            h.update(hashlib.sha256(p.read_bytes()).digest())
    return h.hexdigest()


def watch(folder: Path, cycle: Callable[[int], None], interval: float = 5.0, max_cycles: int | None = None,
          sleep: Callable[[float], None] = time.sleep, polls: int | None = None) -> int:
    """Run ``cycle(n)`` now and after every change. Returns the number of cycles run."""
    last, cycles, polled = None, 0, 0
    while True:
        fp = fingerprint(folder)
        if fp != last:
            last = fp
            cycles += 1
            cycle(cycles)
            if max_cycles is not None and cycles >= max_cycles:
                return cycles
        polled += 1
        if polls is not None and polled >= polls:
            return cycles
        sleep(interval)
