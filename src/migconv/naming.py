"""Identifier mapping shared by every converter: schema renames, CamelCase -> snake_case, variables."""

from __future__ import annotations

import re

_CAMEL1 = re.compile(r"([A-Z]+)([A-Z][a-z])")
_CAMEL2 = re.compile(r"([a-z0-9])([A-Z])")
PG_RESERVED = {
    "all", "analyse", "analyze", "and", "any", "array", "as", "asc", "asymmetric", "both", "case", "cast", "check",
    "collate", "column", "constraint", "create", "current_date", "current_role", "current_time",
    "current_timestamp", "current_user", "default", "deferrable", "desc", "distinct", "do", "else", "end",
    "except", "false", "fetch", "for", "foreign", "from", "grant", "group", "having", "in", "initially",
    "intersect", "into", "lateral", "leading", "limit", "localtime", "localtimestamp", "not", "null", "offset",
    "on", "only", "or", "order", "placing", "primary", "references", "returning", "select", "session_user",
    "some", "symmetric", "table", "then", "to", "trailing", "true", "union", "unique", "user", "using",
    "variadic", "when", "where", "window", "with",
}


def to_snake(name: str) -> str:
    s = _CAMEL1.sub(r"\1_\2", name.strip())
    s = _CAMEL2.sub(r"\1_\2", s)
    return re.sub(r"[\s\-]+", "_", s).lower()


class Naming:
    def __init__(self, schema_map: dict[str, str] | None = None, snake_case: bool = False):
        self.schema_map = {k.lower(): v for k, v in (schema_map or {}).items()}
        self.snake = snake_case

    def ident(self, name: str) -> str:
        n = name.lstrip("#")
        out = to_snake(n) if self.snake else n.lower()
        return f'"{out}"' if out in PG_RESERVED else out

    def schema(self, name: str) -> str:
        if not name:
            return ""
        return self.schema_map.get(name.lower(), self.ident(name))

    def qualified(self, schema: str, name: str) -> str:
        s = self.schema(schema)
        return f"{s}.{self.ident(name)}" if s else self.ident(name)

    @staticmethod
    def param(name: str) -> str:
        """@FromAccount -> p_from_account (T-SQL parameters)."""
        return "p_" + to_snake(name.lstrip("@"))

    @staticmethod
    def local(name: str) -> str:
        """@NewBalance -> v_new_balance (T-SQL locals)."""
        return "v_" + to_snake(name.lstrip("@"))
