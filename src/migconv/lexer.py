"""A small, lossless tokenizer for T-SQL and PL/SQL.

Lossless means joining every token's text gives back the input exactly, so code that
cannot be converted can always be reproduced verbatim (and commented out) in the output.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

WORD, STRING, NUMBER, VAR, QIDENT, COMMENT, SPACE, SYMBOL = (
    "word", "string", "number", "var", "qident", "comment", "space", "symbol",
)


@dataclass
class Token:
    kind: str
    text: str
    line: int

    @property
    def upper(self) -> str:
        return self.text.upper()

    def is_kw(self, *words: str) -> bool:
        return self.kind == WORD and self.text.upper() in words

    @property
    def trivia(self) -> bool:
        return self.kind in (SPACE, COMMENT)


_PATTERNS = [
    (SPACE, r"\s+"),
    (COMMENT, r"--[^\n]*|/\*.*?\*/"),
    (STRING, r"[Nn]?'(?:[^']|'')*'"),
    (QIDENT, r'\[[^\]]*\]|"[^"]*"'),
    (VAR, r"@@?[A-Za-z_][\w$#@]*|:(?:NEW|OLD|new|old)\b|:[A-Za-z_]\w*"),
    (NUMBER, r"\d+(?:\.\d+)?(?:[eE][+-]?\d+)?|\.\d+"),
    (WORD, r"#{1,2}[A-Za-z_][\w$#]*|[A-Za-z_][\w$#]*"),
    (SYMBOL, r":=|<>|!=|>=|<=|\|\||=>|\.\.|[(),;.=<>+\-*/%&|^~!:]"),
]
_RX = re.compile("|".join(f"(?P<{k}_{i}>{p})" for i, (k, p) in enumerate(_PATTERNS)), re.S)


def tokenize(text: str) -> list[Token]:
    out: list[Token] = []
    pos, line = 0, 1
    while pos < len(text):
        m = _RX.match(text, pos)
        if not m:  # unknown character: keep it, never drop input
            out.append(Token(SYMBOL, text[pos], line))
            pos += 1
            continue
        kind = m.lastgroup.rsplit("_", 1)[0]
        tok = m.group()
        out.append(Token(kind, tok, line))
        line += tok.count("\n")
        pos = m.end()
    return out


def join(tokens: list[Token]) -> str:
    return "".join(t.text for t in tokens)


def strip_trivia(tokens: list[Token]) -> list[Token]:
    """Trim leading/trailing whitespace and comments."""
    i, j = 0, len(tokens)
    while i < j and tokens[i].trivia:
        i += 1
    while j > i and tokens[j - 1].trivia:
        j -= 1
    return tokens[i:j]


def significant(tokens: list[Token]) -> list[Token]:
    return [t for t in tokens if not t.trivia]


def unquote(name: str) -> str:
    if len(name) >= 2 and name[0] in "[\"" and name[-1] in "]\"":
        return name[1:-1]
    return name
