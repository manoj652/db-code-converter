"""Find database code objects (procedures, functions, triggers, views, packages) in source files."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from .lexer import QIDENT, WORD, significant, tokenize, unquote

KINDS = {"PROC": "procedure", "PROCEDURE": "procedure", "FUNCTION": "function", "TRIGGER": "trigger",
         "VIEW": "view", "PACKAGE": "package", "TYPE": "type"}
SOURCE_EXTS = {".sql", ".prc", ".fnc", ".pks", ".pkb", ".trg", ".vw", ".pls", ".plb", ".tps", ".tpb"}


@dataclass
class SourceObject:
    dialect: str  # tsql | oracle
    kind: str
    schema: str
    name: str
    text: str
    file: str
    line: int
    package_body: bool = False

    @property
    def fqn(self) -> str:
        return f"{self.schema}.{self.name}" if self.schema else self.name


def detect_dialect(text: str) -> str:
    t = text.upper()
    oracle = len(re.findall(r"^\s*/\s*$", text, re.M)) * 3 + t.count("VARCHAR2") * 2 + t.count(":=") \
        + t.count("NVL(") + t.count("DBMS_") * 2 + len(re.findall(r"\bIS\s*$", t, re.M))
    tsql = len(re.findall(r"^\s*GO\s*$", t, re.M)) * 3 + t.count("@") + t.count("NVARCHAR") \
        + t.count("GETDATE") * 2 + t.count("[DBO]") * 2
    return "oracle" if oracle > tsql else "tsql"


def _batches(text: str, dialect: str) -> list[tuple[str, int]]:
    sep = re.compile(r"^\s*GO\s*;?\s*$" if dialect == "tsql" else r"^\s*/\s*$", re.M | re.I)
    out, pos, line = [], 0, 1
    for m in sep.finditer(text):
        chunk = text[pos:m.start()]
        out.append((chunk, line))
        line += text[pos:m.end()].count("\n")
        pos = m.end()
    out.append((text[pos:], line))
    return [(c, ln) for c, ln in out if c.strip()]


def _split_create(chunk: str) -> list[tuple[str, int]]:
    """A batch may hold several CREATE statements (Oracle files without '/', T-SQL views)."""
    starts = [m.start() for m in re.finditer(
        r"^\s*CREATE\s+(OR\s+(REPLACE|ALTER)\s+)?((NON)?EDITIONABLE\s+)?(PROC|PROCEDURE|FUNCTION|TRIGGER|VIEW|PACKAGE|TYPE)\b",
        chunk, re.I | re.M)]
    if len(starts) <= 1:
        return [(chunk, 0)]
    starts[0] = 0
    return [(chunk[a:b], chunk[:a].count("\n")) for a, b in zip(starts, [*starts[1:], len(chunk)], strict=False)]


def find_objects(text: str, file: str = "<input>", dialect: str | None = None) -> list[SourceObject]:
    dialect = dialect or detect_dialect(text)
    found: list[SourceObject] = []
    for batch, line in _batches(text, dialect):
        for chunk, offset in _split_create(batch):
            sig = significant(tokenize(chunk))
            i = next((k for k, t in enumerate(sig) if t.is_kw("CREATE")), None)
            if i is None:
                continue
            j = i + 1
            if j < len(sig) and sig[j].is_kw("OR"):
                j += 2
            while j < len(sig) and sig[j].is_kw("EDITIONABLE", "NONEDITIONABLE"):
                j += 1
            if j >= len(sig) or sig[j].upper not in KINDS:
                continue
            kind = KINDS[sig[j].upper]
            j += 1
            body = False
            if kind in ("package", "type") and j < len(sig) and sig[j].is_kw("BODY"):
                body, j = True, j + 1
            parts = []
            while j < len(sig) and sig[j].kind in (WORD, QIDENT):
                parts.append(unquote(sig[j].text))
                if j + 1 < len(sig) and sig[j + 1].text == ".":
                    j += 2
                    continue
                break
            if not parts:
                continue
            schema, name = (parts[0], parts[1]) if len(parts) > 1 else ("", parts[0])
            create = sig[i]
            start = _line_start(chunk, create.line)  # object text starts at the CREATE line
            found.append(SourceObject(dialect, kind, schema, name, chunk[start:].strip("\n"), file,
                                      line + offset + create.line - 1, body))
    return found


def _line_start(text: str, line: int) -> int:
    pos = 0
    for _ in range(line - 1):
        pos = text.index("\n", pos) + 1
    return pos


def load_sources(paths: list[Path], dialect: str | None = None) -> list[SourceObject]:
    objs: list[SourceObject] = []
    for p in paths:
        files = sorted(f for f in p.rglob("*") if f.suffix.lower() in SOURCE_EXTS) if p.is_dir() else [p]
        for f in files:
            text = f.read_text(encoding="utf-8-sig", errors="replace")
            objs += find_objects(text, str(f.as_posix()), dialect)
    return objs
