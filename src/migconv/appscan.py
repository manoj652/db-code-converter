"""Find SQL embedded in application code and suggest the target-dialect version.

Covers string literals in Java / Kotlin / C# / Python (including "..." + "..." concatenation,
Java text blocks and C# verbatim strings) and MyBatis / iBATIS XML mappers (#{param} and ${param}).
Dynamic mapper tags (<if>, <where>, <foreach> ...) are flattened for analysis and reported.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path

from .issues import ConvertedObject
from .naming import Naming
from .sqlxlate import Todo, Translator

APP_EXTS = {".java", ".kt", ".cs", ".py", ".scala", ".groovy"}
SQL_START = re.compile(r"^\s*(SELECT|INSERT\s+INTO|UPDATE\s+\w|DELETE\s+FROM|MERGE\s+INTO|WITH\s+\w+\s+AS|EXEC(UTE)?\s+\w|"
                       r"\{\s*call\b|CALL\s+\w)", re.I)


@dataclass
class Found:
    file: str
    line: int
    sql: str
    origin: str  # string | text-block | mybatis


def _strings(text: str, ext: str) -> list[tuple[int, str, str]]:
    """(line, value, origin) for every string literal; adjacent '+' concatenations are joined."""
    out: list[tuple[int, str, str]] = []
    pats = [(r'"""(.*?)"""', "text-block")]
    if ext == ".cs":
        pats.append((r'@"((?:[^"]|"")*)"', "verbatim"))
    pats.append((r'"((?:\\.|[^"\\\n])*)"(?:\s*\+\s*(?:\n\s*)?"((?:\\.|[^"\\\n])*)")*', "string"))
    taken: list[tuple[int, int]] = []
    for pat, origin in pats:
        for m in re.finditer(pat, text, re.S):
            if any(a <= m.start() < b for a, b in taken):
                continue
            taken.append((m.start(), m.end()))
            if origin == "string":
                parts = re.findall(r'"((?:\\.|[^"\\\n])*)"', m.group(0))
                value = "".join(parts)
            elif origin == "verbatim":
                value = m.group(1).replace('""', '"')
            else:
                value = m.group(1)
            value = value.replace('\\"', '"').replace("\\n", " ").replace("\\t", " ")
            out.append((text[: m.start()].count("\n") + 1, value, origin))
    if ext == ".py":
        for m in re.finditer(r"(?<![\"\w])'((?:\\.|[^'\\\n])*)'", text):
            out.append((text[: m.start()].count("\n") + 1, m.group(1), "string"))
    return out


def _mybatis(path: Path) -> list[Found]:
    try:
        root = ET.parse(path).getroot()
    except ET.ParseError:
        return []
    if root.tag not in ("mapper", "sqlMap"):
        return []
    raw = path.read_text(encoding="utf-8", errors="replace")
    found = []
    for el in root.iter():
        if el.tag not in ("select", "insert", "update", "delete", "sql", "statement", "procedure"):
            continue
        sql = " ".join(_flatten(el).split())
        sql = re.sub(r"\b(WHERE|SET)\s+(AND|OR|,)\s+", r"\1 ", sql, flags=re.I)
        sql = re.sub(r",\s*(WHERE|$)", r" \1", sql, flags=re.I).strip()
        if not sql:
            continue
        ident = el.attrib.get("id", "")
        m = re.search(rf'id\s*=\s*"{re.escape(ident)}"', raw) if ident else None
        line = raw[: m.start()].count("\n") + 1 if m else 1
        dynamic = any(child.tag in ("if", "where", "foreach", "choose", "trim", "set", "dynamic", "isNotNull",
                                    "isNotEmpty", "iterate") for child in el.iter())
        found.append(Found(str(path.as_posix()), line, sql, "mybatis-dynamic" if dynamic else "mybatis"))
    return found


def _flatten(el: ET.Element) -> str:
    """Render a mapper element the way MyBatis would with every optional branch included."""
    out = [el.text or ""]
    for child in el:
        tag = child.tag
        inner = _flatten(child)
        if tag == "where":
            out.append(f" WHERE {inner} ")
        elif tag == "set":
            out.append(f" SET {inner} ")
        elif tag == "trim":
            out.append(f" {child.attrib.get('prefix', '')} {inner} {child.attrib.get('suffix', '')} ")
        elif tag in ("foreach", "iterate"):
            out.append(f" {child.attrib.get('open', '')}{inner}{child.attrib.get('close', '')} ")
        elif tag in ("include", "bind", "selectKey"):
            pass
        else:  # if / choose / when / otherwise / isNotNull ...
            out.append(f" {inner} ")
        out.append(child.tail or "")
    return "".join(out)


def _sql_shaped(value: str) -> bool:
    """Reject prose such as 'Select your account' that only starts like SQL."""
    up = value.upper()
    if up.lstrip().startswith("SELECT"):
        return bool(re.search(r"\bFROM\b", up) or re.match(r"\s*SELECT\s+[\w@:?(*'.\-]+(\s*,|\s*$|\s+AS\b)", up))
    if up.lstrip().startswith("UPDATE"):
        return " SET " in f" {up} "
    return True


def find_sql(paths: list[Path]) -> list[Found]:
    found: list[Found] = []
    for p in paths:
        files = sorted(f for f in p.rglob("*") if f.is_file()) if p.is_dir() else [p]
        for f in files:
            if f.suffix.lower() == ".xml":
                found += _mybatis(f)
            elif f.suffix.lower() in APP_EXTS:
                text = f.read_text(encoding="utf-8", errors="replace")
                for line, value, origin in _strings(text, f.suffix.lower()):
                    if SQL_START.match(value) and len(value) > 12 and _sql_shaped(value):
                        found.append(Found(str(f.as_posix()), line, " ".join(value.split()), origin))
    return found


_PARAM = re.compile(r"#\{\s*([\w.]+)[^}]*\}|\$\{\s*([\w.]+)\s*\}")


_TSQL_HINTS = re.compile(r"\bTOP\s*\(?\d|\bISNULL\s*\(|\bGETDATE\s*\(|\bNOLOCK\b|\bDATEDIFF\s*\(|\[\w+\]|"
                         r"(?<![@\w])@\w+|\{\s*call\b|^\s*EXEC\b|\bdbo\.", re.I | re.M)
_ORACLE_HINTS = re.compile(r"\bNVL2?\s*\(|\bROWNUM\b|\bSYSDATE\b|\(\+\)|\bDECODE\s*\(|\.NEXTVAL\b|"
                           r"\bFROM\s+dual\b|#\{", re.I)


def guess_dialect(sql: str, default: str) -> str:
    t, o = len(_TSQL_HINTS.findall(sql)), len(_ORACLE_HINTS.findall(sql))
    if t > o:
        return "tsql"
    if o > t:
        return "oracle"
    return default


def scan_app(paths: list[Path], dialect: str, naming: Naming, default: str = "tsql") -> list[ConvertedObject]:
    """dialect 'auto' decides per statement (mixed estates: Java on SQL Server, MyBatis on Oracle)."""
    out = []
    for f in find_sql(paths):
        stmt_dialect = guess_dialect(f.sql, default) if dialect == "auto" else dialect
        out.append(_scan_one(f, stmt_dialect, naming))
    return out


def _scan_one(f: Found, dialect: str, naming: Naming) -> ConvertedObject:
    xl = Translator(dialect, naming)
    obj = ConvertedObject("app-sql", f.file, f"line {f.line}", f.file, f.line, f.sql, "", f"line {f.line}")
    obj.dialect = dialect
    sql, params = f.sql, []

    def mark(name: str, kind: str) -> str:
        params.append((name, kind))
        return f"migconv_p_{len(params)}"

    masked = _PARAM.sub(lambda m: mark(m.group(1) or m.group(2), m.group(0)[0]), sql)
    if dialect == "tsql":  # ADO.NET @Param placeholders stay named parameters (Npgsql accepts @name)
        masked = re.sub(r"(?<![@\w])@(\w+)", lambda m: mark(m.group(1), "@"), masked)
    counter = iter(range(1, 100_000))
    masked = re.sub(r"\?", lambda _m: f"migconv_q_{next(counter)}", masked)
    if any(kind == "$" for _, kind in params):
        obj.add("MC-DYNAMIC-SQL", "MyBatis ${...} substitution is string concatenation: injection risk",
                f.line, sql, "Use #{...} parameters")
    if f.origin == "mybatis-dynamic":
        obj.add("MC-APP-SQL", "Dynamic MyBatis SQL (<if>/<where>/<foreach>) analysed in flattened form", f.line)
    call = re.match(r"\s*(\{\s*call\s+|EXEC(?:UTE)?\s+)([\w.\[\]]+)", masked, re.I)
    try:
        if call:
            target = masked
            obj.add("MC-APP-SQL", "Stored-procedure call: use CALL; result sets come back as refcursors",
                    f.line, sql, f"CALL {naming.qualified(*_split_name(call.group(2)))}(...)")
        else:
            target = xl.statement(masked, obj, f.line, {})
    except Todo as e:
        obj.add(e.rule, str(e), f.line, sql)
        target = sql
    target = _restore(target, params)
    obj.target_text = target
    if call or any(i.severity == "error" for i in obj.issues):
        return obj
    portable = _portable(masked, dialect, params, sql)
    if portable and not obj.issues:
        same = _norm(sql) == _norm(target)
        obj.add("MC-APP-SQL-OK", "Portable as written" if same else "Portable; only object names change",
                f.line, None, None if same else target)
    else:
        obj.add("MC-APP-SQL", "Dialect-specific SQL: use the converted statement", f.line, sql, target)
    return obj


def _restore(text: str, params: list[tuple[str, str]]) -> str:
    for i, (name, kind) in reversed(list(enumerate(params, 1))):
        form = {"$": "${" + name + "}", "#": "#{" + name + "}", "@": "@" + name}[kind]
        text = text.replace(f"migconv_p_{i}", form)
    return re.sub(r"migconv_q_\d+", "?", text)


def _norm(sql: str) -> str:
    return " ".join(re.sub(r'[\[\]"]', "", sql).lower().split())


def _portable(masked: str, dialect: str, params: list, original: str) -> bool:
    """Same text after a names-preserving translation means only object names would change."""
    try:
        plain = Translator(dialect, Naming()).statement(masked, ConvertedObject("app-sql", "", "", "", 0, ""), 0, {})
    except Todo:
        return False
    return _norm(_restore(plain, params)) == _norm(original)


def _split_name(name: str) -> tuple[str, str]:
    parts = [p.strip("[]") for p in name.split(".")]
    return (parts[-2], parts[-1]) if len(parts) >= 2 else ("dbo", parts[0])
