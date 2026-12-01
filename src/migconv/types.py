"""Source type -> PostgreSQL type for parameters, variables and return types."""

from __future__ import annotations

import re

_TSQL = {
    "tinyint": "smallint", "smallint": "smallint", "int": "integer", "integer": "integer", "bigint": "bigint",
    "bit": "boolean", "money": "numeric(19,4)", "smallmoney": "numeric(10,4)", "real": "real",
    "float": "double precision", "date": "date", "time": "time", "datetime": "timestamp(3)",
    "smalldatetime": "timestamp(0)", "datetimeoffset": "timestamptz", "uniqueidentifier": "uuid",
    "text": "text", "ntext": "text", "image": "bytea", "xml": "xml", "sysname": "varchar(128)",
    "timestamp": "bytea", "rowversion": "bytea", "sql_variant": "text", "hierarchyid": "text",
}
_ORACLE = {
    "pls_integer": "integer", "binary_integer": "integer", "simple_integer": "integer", "integer": "integer",
    "int": "integer", "smallint": "smallint", "boolean": "boolean", "date": "timestamp(0)", "clob": "text",
    "nclob": "text", "blob": "bytea", "raw": "bytea", "long": "text", "binary_float": "real",
    "binary_double": "double precision", "float": "double precision", "xmltype": "xml", "rowid": "text",
    "sys_refcursor": "refcursor", "timestamp": "timestamp(6)",
}

_RX = re.compile(
    r"^\s*([A-Za-z_]\w*(?:\s+(?:varying|precision))?)\s*(?:\(\s*([^)]*)\))?\s*(.*)$", re.S | re.I
)


def map_type(source: str, dialect: str) -> tuple[str, list[str]]:
    """Returns (postgres type, rule ids to raise)."""
    raw = source.strip()
    low = raw.lower()
    if "%type" in low or "%rowtype" in low:
        return raw.lower(), []  # PL/pgSQL supports both anchors
    m = _RX.match(raw)
    if not m:
        return raw, []
    base, args, rest = m.group(1).strip().lower(), (m.group(2) or "").strip(), m.group(3).strip().lower()
    rules: list[str] = []
    if dialect == "tsql":
        if base in ("money", "smallmoney"):
            rules.append("MC-MONEY-TYPE")
        if base in ("decimal", "numeric"):
            return f"numeric({args})" if args else "numeric", rules
        if base in ("varchar", "nvarchar", "char", "nchar", "varbinary", "binary"):
            if args.lower() == "max":
                return ("bytea" if "binary" in base else "text"), rules
            if "binary" in base:
                return "bytea", rules
            pg = "char" if base in ("char", "nchar") else "varchar"
            return (f"{pg}({args})" if args else pg), rules
        if base in ("datetime2", "time") and args:
            return f"{'timestamp' if base == 'datetime2' else 'time'}({min(int(args), 6)})", rules
        if base == "datetime2":
            return "timestamp(6)", rules
        if base == "datetimeoffset":
            return f"timestamptz({min(int(args), 6)})" if args else "timestamptz", rules
        if base == "float" and args:
            return ("real" if int(args) <= 24 else "double precision"), rules
        return _TSQL.get(base, base), rules
    # oracle
    if base in ("number", "numeric", "decimal"):
        if not args:
            return "numeric", rules
        parts = [a.strip() for a in args.split(",")]
        if parts[0] == "*":
            return f"numeric(38,{parts[1]})" if len(parts) > 1 else "numeric", rules
        return f"numeric({','.join(parts)})", rules
    if base in ("varchar2", "nvarchar2", "varchar", "char", "nchar"):
        n = re.sub(r"\s*(byte|char)\s*$", "", args, flags=re.I)
        pg = "char" if base in ("char", "nchar") else "varchar"
        return (f"{pg}({n})" if n else ("text" if pg == "varchar" else "char")), rules
    if base.startswith("timestamp"):
        tz = "with time zone" in (base + " " + rest)
        p = f"({args})" if args else ""
        return (f"timestamptz{p}" if tz else f"timestamp{p}"), rules
    return _ORACLE.get(base, base), rules
