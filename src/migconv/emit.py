"""Shared PL/pgSQL emission helpers."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

IND = "    "


@dataclass
class Out:
    lines: list[str] = field(default_factory=list)
    depth: int = 1

    def add(self, text: str) -> None:
        for ln in text.splitlines() or [""]:
            self.lines.append(f"{IND * self.depth}{ln}" if ln.strip() else "")

    def raw(self, text: str) -> None:
        """Text that already carries its own indentation (todo blocks)."""
        for ln in text.splitlines():
            self.lines.append(f"{IND * self.depth}{ln}")

    def text(self) -> str:
        return "\n".join(self.lines)


def end(sql: str) -> str:
    sql = sql.rstrip().rstrip(";").rstrip()
    return sql + ";"


def split_top(text: str, sep: str = ",") -> list[str]:
    """Split on a separator outside parentheses and quotes."""
    out, depth, cur, q = [], 0, [], None
    for ch in text:
        if q:
            cur.append(ch)
            if ch == q:
                q = None
            continue
        if ch in ("'", '"'):
            q = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        if ch == sep and depth == 0:
            out.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    if "".join(cur).strip():
        out.append("".join(cur))
    return [p.strip() for p in out]


def insert_into(sql: str, targets: list[str]) -> str:
    """Insert 'INTO a, b' before the top-level FROM of a single-line SELECT (or at the end)."""
    depth, q, i = 0, None, 0
    up = sql.upper()
    while i < len(sql):
        ch = sql[i]
        if q:
            if ch == q:
                q = None
        elif ch in ("'", '"'):
            q = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif depth == 0 and re.match(r"\sFROM\s", up[i:i + 6]):
            return f"{sql[:i]} INTO {', '.join(targets)}{sql[i:]}"
        i += 1
    return f"{sql} INTO {', '.join(targets)}"


def dollar_body(header: str, declare: list[str], body: str, footer: str = "", pragma: str = "") -> str:
    parts = [header, "AS $$"]
    if pragma:
        parts.append(pragma)
    if declare:
        parts.append("DECLARE")
        parts += [f"{IND}{d}" for d in declare]
    parts += ["BEGIN", body, "END;", "$$;"]
    if footer:
        parts.append(footer)
    return "\n".join(parts)
