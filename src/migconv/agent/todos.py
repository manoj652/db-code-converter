"""Find the fail-closed MIGCONV-TODO blocks in converted code and splice replacements in."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass

_HEAD = re.compile(r"^(\s*)-- MIGCONV-TODO \[([A-Z0-9-]+)\] (.*)$")


@dataclass
class TodoBlock:
    rule: str
    message: str
    original: str  # the source code that was not converted
    start: int  # first line index (the -- MIGCONV-TODO line)
    end: int  # last line index (the RAISE / DO line), inclusive
    indent: str
    toplevel: bool

    def to_dict(self) -> dict:
        d = asdict(self)
        d.pop("start")
        d.pop("end")
        return d


def find_todos(sql: str) -> list[TodoBlock]:
    lines = sql.split("\n")
    out, i = [], 0
    while i < len(lines):
        m = _HEAD.match(lines[i])
        if not m:
            i += 1
            continue
        indent, rule, msg = m.group(1), m.group(2), m.group(3)
        j, original = i + 1, []
        while j < len(lines) and lines[j].strip().startswith("--   "):
            original.append(lines[j].strip()[5:])
            j += 1
        if j < len(lines) and "MIGCONV-TODO" in lines[j] and "RAISE EXCEPTION" in lines[j]:
            out.append(TodoBlock(rule, msg, "\n".join(original), i, j, indent, lines[j].lstrip().startswith("DO $$")))
            i = j + 1
        else:
            i = j
    return out


def replace_todo(sql: str, block: TodoBlock, replacement: str) -> str:
    lines = sql.split("\n")
    new = [f"{block.indent}{ln}" if ln.strip() else ln for ln in replacement.strip("\n").split("\n")]
    return "\n".join(lines[: block.start] + new + lines[block.end + 1:])
