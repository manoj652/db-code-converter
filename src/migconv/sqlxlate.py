"""Single-statement translation: safety pre-checks, variable substitution, sqlglot transpile, renaming.

sqlglot does the grammar work; this module makes it safe for financial code by refusing the
constructs it gets silently wrong (Oracle (+) joins, CONNECT BY, DELETE TOP, FORMAT ...) and by
recording every approximation it reports.
"""

from __future__ import annotations

import logging
import re
from contextlib import contextmanager

import sqlglot
from sqlglot import exp
from sqlglot.errors import ErrorLevel, ParseError

from .issues import ConvertedObject
from .lexer import VAR, WORD, join, tokenize
from .naming import Naming
from .types import map_type

MONEY_WORDS = re.compile(
    r"(amount|amt|balance|bal|price|fee|charge|interest|principal|debit|credit|cost|tax|premium|payment|"
    r"overdraft|exposure|limit|total|emi|instal+ment|accru)", re.I)


class Todo(Exception):
    def __init__(self, rule: str, message: str):
        super().__init__(message)
        self.rule = rule


class _Capture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.WARNING)
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(record.getMessage())


@contextmanager
def _captured():
    log = logging.getLogger("sqlglot")
    h = _Capture()
    log.addHandler(h)
    old = log.propagate
    log.propagate = False
    try:
        yield h.messages
    finally:
        log.removeHandler(h)
        log.propagate = old


def todo_block(rule: str, message: str, original: str, indent: str = "", toplevel: bool = False) -> str:
    """Unconverted code fails closed: it compiles, but raises if that path is ever executed.

    Inside a routine the TODO is a RAISE statement; for a whole object it is a DO block, so a
    deployment script stops at it instead of silently skipping the object."""
    safe = message.replace("'", "''")[:150]
    lines = [f"{indent}-- MIGCONV-TODO [{rule}] {message}"]
    lines += [f"{indent}--   {ln}" for ln in original.strip().splitlines()]
    if toplevel:
        lines.append(f"DO $$ BEGIN RAISE EXCEPTION 'MIGCONV-TODO [{rule}] {safe}'; END $$;")
    else:
        lines.append(f"{indent}RAISE EXCEPTION 'MIGCONV-TODO [{rule}] {safe}';")
    return "\n".join(lines)


class Translator:
    def __init__(self, dialect: str, naming: Naming):
        self.dialect = dialect  # tsql | oracle
        self.naming = naming
        self.string_vars: set[str] = set()  # target names of text-typed variables (T-SQL '+' -> '||')
        self.date_vars: set[str] = set()  # date/timestamp variables (Oracle TRUNC(d) -> DATE_TRUNC)
        self.routines: dict[str, str] = {}  # unqualified routine name -> qualified target (package members)
        self._obj: ConvertedObject | None = None
        self._line: int | None = None
        self._snippet: str | None = None

    # ------------------------------------------------------------------ public API
    def statement(self, sql: str, obj: ConvertedObject, line: int | None, varmap: dict[str, str]) -> str:
        """Translate one SQL statement. Raises Todo when it must not be converted automatically."""
        text = self._precheck(sql, obj, line)
        text = self._substitute(text, varmap)
        return self._transpile(text, obj, line)

    def expression(self, sql: str, obj: ConvertedObject, line: int | None, varmap: dict[str, str]) -> str:
        text = self._precheck(sql, obj, line)
        text = self._substitute(text, varmap)
        out = self._transpile(f"SELECT {text}", obj, line)
        return re.sub(r"^SELECT\s+", "", out, count=1)

    def condition(self, sql: str, obj: ConvertedObject, line: int | None, varmap: dict[str, str]) -> str:
        text = self._precheck(sql, obj, line)
        text = self._substitute(text, varmap)
        out = self._transpile(f"SELECT 1 WHERE {text}", obj, line)
        return re.sub(r"^SELECT 1 WHERE\s+", "", out, count=1)

    # ------------------------------------------------------------------ checks
    def _precheck(self, sql: str, obj: ConvertedObject, line: int | None) -> str:
        up = sql.upper()
        snippet = " ".join(sql.split())[:200]
        if re.search(r"\(\s*\+\s*\)", sql):
            raise Todo("MC-OUTER-JOIN-PLUS", "Oracle (+) outer join must be rewritten as LEFT/RIGHT JOIN")
        if re.search(r"\bCONNECT\s+BY\b", up):
            raise Todo("MC-CONNECT-BY", "CONNECT BY hierarchy: rewrite as WITH RECURSIVE")
        if re.search(r"\bDELETE\s+TOP\b", up):
            raise Todo("MC-DELETE-TOP", "DELETE TOP (n) has no PostgreSQL form")
        if re.search(r"\bFORMAT\s*\(", up):
            raise Todo("MC-FORMAT", "FORMAT() with .NET format strings: use to_char()")
        if re.search(r"@@ERROR\b", up):
            raise Todo("MC-ERROR-VAR", "@@ERROR checks: use an EXCEPTION block")
        if re.search(r"@@TRANCOUNT\b|\bXACT_STATE\s*\(", up):
            raise Todo("MC-TRANCOUNT", "@@TRANCOUNT / XACT_STATE() not available")
        m = re.match(r"\s*UPDATE\s+([A-Za-z_]\w*)\s+SET\b", sql, re.I)
        if m and re.search(r"\bFROM\b", up) and re.search(
                rf"\bFROM\b.*?[\w\].]+\s+(AS\s+)?{re.escape(m.group(1))}\b", sql, re.I | re.S):
            raise Todo("MC-UPDATE-FROM-ALIAS", "UPDATE <alias> ... FROM: rewrite as UPDATE <table> SET ... FROM ...")
        if re.search(r"\bSYSDATETIMEOFFSET\s*\(\s*\)", up):
            sql = re.sub(r"\bSYSDATETIMEOFFSET\s*\(\s*\)", "CURRENT_TIMESTAMP", sql, flags=re.I)
            obj.add("MC-NOW-TZ", "Current date/time used: confirm the server time zone and business-date logic",
                    line, snippet)
        if re.search(r"\bTRY_(CAST|CONVERT)\s*\(", up):
            obj.add("MC-TRY-CONVERT", "TRY_CAST/TRY_CONVERT became CAST, which raises on bad input", line, snippet)
        if re.search(r"\b(NOLOCK|READUNCOMMITTED)\b", up):
            obj.add("MC-NOLOCK", "NOLOCK hint removed", line, snippet)
        if re.search(r"\b(GETDATE|SYSDATETIME|GETUTCDATE|SYSUTCDATETIME|SYSDATE|SYSTIMESTAMP)\b", up):
            obj.add("MC-NOW-TZ", "Current date/time used: confirm the server time zone and business-date logic",
                    line, snippet)
        if re.search(r"\bDATEDIFF\s*\(", up):
            obj.add("MC-DATEDIFF", "DATEDIFF converted to interval arithmetic", line, snippet)
        if re.search(r"\bLEN\s*\(", up):
            obj.add("MC-LEN-TRIM", "LEN() converted to LENGTH()", line, snippet)
        if re.search(r"\bSCOPE_IDENTITY\s*\(\s*\)|@@IDENTITY\b", up):
            obj.add("MC-IDENTITY-FETCH", "SCOPE_IDENTITY()/@@IDENTITY became lastval()", line, snippet,
                    "INSERT ... RETURNING id INTO v_id")
            sql = re.sub(r"\bSCOPE_IDENTITY\s*\(\s*\)|@@IDENTITY\b", "LASTVAL()", sql, flags=re.I)
        for cast in re.finditer(r"\bCAST\s*\((.{1,80}?)\s+AS\s+(FLOAT|REAL|DOUBLE)\b", sql, re.I | re.S):
            if MONEY_WORDS.search(cast.group(1)):
                obj.add("MC-MONEY-FLOAT", f"Monetary expression cast to {cast.group(2).upper()}", line, snippet,
                        "Use numeric(19,4)")
        if re.search(r"\bROUND\s*\([^()]*,[^()]*,\s*1\s*\)", sql, re.I):
            obj.add("MC-ROUNDING", "ROUND(x, n, 1) truncates in T-SQL: converted to TRUNC", line, snippet)
            sql = re.sub(r"\bROUND\s*\(([^()]*),([^()]*),\s*1\s*\)", r"TRUNC(\1,\2)", sql, flags=re.I)
        if self.dialect == "oracle":
            pkg = re.search(r"\b((?:DBMS|UTL|OWA|APEX)_\w+)\s*\.", sql, re.I)
            if pkg and not up.lstrip().startswith("DBMS_OUTPUT"):
                raise Todo("MC-UNSUPPORTED-SQL", f"Oracle supplied package {pkg.group(1).upper()}")
            if re.search(r"(=|<>|!=)\s*''|''\s*(=|<>|!=)|\bNVL\s*\([^,]+,\s*''\s*\)", sql):
                obj.add("MC-EMPTY-STRING", "Comparison with '' (always NULL in Oracle)", line, snippet)
            if re.search(r"\.\s*(NEXTVAL|CURRVAL)\b", up):
                obj.add("MC-SEQUENCE", "Sequence call converted", line, snippet)
                sql = re.sub(r"([A-Za-z_][\w$#]*(?:\.[A-Za-z_][\w$#]*)?)\s*\.\s*NEXTVAL\b",
                             lambda m: f"NEXTVAL('{self._seq(m.group(1))}')", sql, flags=re.I)
                sql = re.sub(r"([A-Za-z_][\w$#]*(?:\.[A-Za-z_][\w$#]*)?)\s*\.\s*CURRVAL\b",
                             lambda m: f"CURRVAL('{self._seq(m.group(1))}')", sql, flags=re.I)
        return sql

    def _seq(self, name: str) -> str:
        parts = name.split(".")
        return self.naming.qualified(parts[0], parts[1]) if len(parts) == 2 else self.naming.ident(parts[0])

    # ------------------------------------------------------------------ variables
    def _substitute(self, sql: str, varmap: dict[str, str]) -> str:
        toks = tokenize(sql)
        for t in toks:
            if t.kind == VAR:
                low = t.text.lower()
                if low in (":new", ":old"):
                    t.text = low[1:].upper()
                elif low == "@@rowcount":
                    t.text = "v_rowcount"
                elif low.startswith("@@"):
                    continue
                elif low.startswith("@"):
                    t.text = varmap.get(low, Naming.local(t.text))
                elif low.startswith(":"):  # bind variable
                    t.text = low[1:]
            elif t.kind == WORD and t.text.startswith("#"):
                t.text = t.text.lstrip("#")
        return join(toks)

    # ------------------------------------------------------------------ transpile
    def _transpile(self, sql: str, obj: ConvertedObject, line: int | None) -> str:
        self._obj, self._line, self._snippet = obj, line, " ".join(sql.split())[:200]
        with _captured() as warnings:
            try:
                tree = sqlglot.parse_one(sql, read=self.dialect, error_level=ErrorLevel.RAISE)
            except (ParseError, sqlglot.errors.TokenError) as e:
                raise Todo("MC-PARSE", f"Could not parse: {str(e).splitlines()[0][:160]}") from e
            if tree is None:
                raise Todo("MC-PARSE", "Empty statement")
            tree = self._rownum(tree)
            tree = tree.transform(self._rename)
            tree = self._text_pass(tree)
            out = tree.sql(dialect="postgres", unsupported_level=ErrorLevel.WARN)
        for w in dict.fromkeys(warnings):
            if "Outer join" in w:
                raise Todo("MC-OUTER-JOIN-PLUS", w)
            obj.add("MC-SQLGLOT-WARN", w, line, " ".join(sql.split())[:200])
        return out

    def _rownum(self, tree: exp.Expression) -> exp.Expression:
        cols = [c for c in tree.find_all(exp.Column) if c.name.upper() == "ROWNUM" and not c.table]
        if not cols:
            return tree
        select = tree if isinstance(tree, exp.Select) else None
        where = select.args.get("where") if select else None
        if select is None or where is None or len(cols) != 1:
            raise Todo("MC-ROWNUM", "ROWNUM outside a simple 'WHERE ROWNUM <= n' filter")
        cmp = cols[0].parent
        if not isinstance(cmp, (exp.LTE, exp.LT)) or not isinstance(cmp.expression, exp.Literal):
            raise Todo("MC-ROWNUM", "ROWNUM comparison is not 'ROWNUM <= n'")
        n = int(cmp.expression.name) - (1 if isinstance(cmp, exp.LT) else 0)
        parent = cmp.parent
        if isinstance(parent, exp.Where):
            select.set("where", None)
        elif isinstance(parent, exp.And):
            other = parent.right if parent.left is cmp else parent.left
            parent.replace(other)
        else:
            raise Todo("MC-ROWNUM", "ROWNUM inside OR / nested condition")
        if select.args.get("order"):
            raise Todo("MC-ROWNUM", "ROWNUM with ORDER BY in the same query block filters before sorting in Oracle")
        return select.limit(n)

    def _text_pass(self, tree: exp.Expression) -> exp.Expression:
        """N'..' -> '..', and T-SQL string '+' -> '||' (children before parents)."""
        for nat in list(tree.find_all(exp.National)):
            lit = exp.Literal.string(nat.this)
            if nat is tree:
                return lit
            nat.replace(lit)
        if self.dialect != "tsql":
            return tree
        for add in reversed(list(tree.find_all(exp.Add))):
            if self._stringy(add.this) or self._stringy(add.expression):
                pipe = exp.DPipe(this=add.this, expression=add.expression, safe=True)
                if add is tree:
                    tree = pipe
                else:
                    add.replace(pipe)
        return tree

    def _note(self, rule: str, message: str) -> None:
        if self._obj is not None:
            self._obj.add(rule, message, self._line, self._snippet)

    def _datey(self, node: exp.Expression) -> bool:
        if isinstance(node, (exp.CurrentTimestamp, exp.CurrentDate, exp.DateTrunc, exp.StrToTime, exp.StrToDate)):
            return True
        name = node.name.lower() if isinstance(node, exp.Column) else ""
        return name in self.date_vars or bool(re.search(r"(date|_on$|_dt$|_ts$|time|sysdate|_at$)", name))

    def _stringy(self, node: exp.Expression) -> bool:
        """Is this T-SQL expression text-typed? ('+' then means concatenation, '||' in PostgreSQL)."""
        if isinstance(node, (exp.National, exp.DPipe, exp.Concat)):
            return True
        if isinstance(node, exp.Literal):
            return node.is_string
        if isinstance(node, (exp.Cast, exp.TryCast)):
            return _is_text_type(node.to)
        if isinstance(node, exp.Column) and not node.table:
            return node.name.lower() in self.string_vars
        if isinstance(node, exp.Add):
            return self._stringy(node.this) or self._stringy(node.expression)
        if isinstance(node, exp.Paren):
            return self._stringy(node.this)
        if isinstance(node, (exp.Upper, exp.Lower, exp.Trim, exp.Substring, exp.Left, exp.Right)):
            return True
        if isinstance(node, exp.Anonymous):
            return str(node.this).upper() in _TEXT_FUNCS
        return False

    def _rename(self, node: exp.Expression) -> exp.Expression:
        n = self.naming
        if isinstance(node, exp.Table) and isinstance(node.this, exp.Identifier):
            name = node.name
            if name.lower() == "dual" and not node.args.get("db"):
                return node
            node.set("this", _ident(n.ident(name)))
            db = node.args.get("db")
            if isinstance(db, exp.Identifier) and db.name:
                node.set("db", _ident(n.schema(db.name)))
        elif isinstance(node, exp.Column):
            if isinstance(node.this, exp.Identifier) and node.name.upper() not in ("NEW", "OLD"):
                node.set("this", _ident(n.ident(node.name)))
            tbl = node.args.get("table")
            if isinstance(tbl, exp.Identifier) and tbl.name.upper() not in ("NEW", "OLD"):
                node.set("table", _ident(n.ident(tbl.name)))
        elif isinstance(node, exp.TableAlias) and isinstance(node.this, exp.Identifier):
            node.set("this", _ident(n.ident(node.name)))
        elif isinstance(node, exp.Alias) and isinstance(node.args.get("alias"), exp.Identifier):
            node.set("alias", _ident(n.ident(node.alias)))
        elif isinstance(node, exp.Anonymous) and isinstance(node.this, str):
            fname = node.this.upper()
            if fname == "TRUNC" and len(node.expressions) == 1:
                arg = node.expressions[0]
                if self._datey(arg):
                    return sqlglot.parse_one(f"DATE_TRUNC('day', {arg.transform(self._rename).sql(dialect='postgres')})", read="postgres")
                return node
            if node.this.lower() in self.routines:
                node.set("this", self.routines[node.this.lower()])
            elif fname.startswith(("DBMS_", "UTL_")) or fname in ("SYS_CONTEXT", "USERENV"):
                raise Todo("MC-UNSUPPORTED-SQL", f"Oracle built-in {node.this}")
            else:
                node.set("this", n.ident(node.this).strip('"'))
        elif isinstance(node, exp.Dot) and isinstance(node.expression, exp.Anonymous):
            left = node.this
            if isinstance(left, (exp.Column, exp.Identifier)) and left.name:
                node.set("this", _ident(n.schema(left.name)))
        elif isinstance(node, exp.MonthsBetween):
            raise Todo("MC-UNSUPPORTED-SQL", "MONTHS_BETWEEN: use age()/extract with the bank's day-count rule")
        elif isinstance(node, exp.AddMonths):
            self._note("MC-ADD-MONTHS", "ADD_MONTHS became + n * interval '1 month' (month-end dates differ)")
            a = node.this.transform(self._rename).sql(dialect="postgres")
            m = node.expression.transform(self._rename).sql(dialect="postgres")
            return sqlglot.parse_one(f"(CAST({a} AS TIMESTAMP) + ({m}) * INTERVAL '1 month')", read="postgres")
        elif isinstance(node, exp.ToNumber) and node.args.get("format") is None:
            return exp.Cast(this=node.this, to=exp.DataType.build("numeric"))  # never DOUBLE PRECISION
        elif isinstance(node, exp.Identifier) and isinstance(node.parent, (exp.Schema, exp.ColumnDef)):
            return _ident(n.ident(node.name))  # INSERT INTO t (col, ...) column list
        elif isinstance(node, exp.Div):
            # Oracle division is decimal; T-SQL division keeps operand types. Never let sqlglot
            # turn it into DOUBLE PRECISION (money would become float).
            if self.dialect == "oracle" and not node.args.get("typed"):
                left = node.this
                if not (isinstance(left, exp.Cast) or (isinstance(left, exp.Literal) and "." in left.name)):
                    node.set("this", exp.Cast(this=left, to=exp.DataType.build("numeric")))
            node.set("typed", True)
            return node
        elif isinstance(node, exp.DataType):
            src = node.sql(dialect=self.dialect)
            pg, _ = map_type(src, self.dialect)
            if pg.lower() != src.lower():
                try:
                    return exp.DataType.build(pg, dialect="postgres")
                except Exception:
                    return node
        return node


_TEXT_FUNCS = {"CONCAT", "LEFT", "RIGHT", "SUBSTRING", "UPPER", "LOWER", "LTRIM", "RTRIM", "TRIM", "REPLACE",
               "STUFF", "REPLICATE", "STR", "CHAR", "NCHAR", "QUOTENAME", "FORMAT"}


def _is_text_type(dt: exp.DataType | None) -> bool:
    return dt is not None and dt.this in (exp.DataType.Type.VARCHAR, exp.DataType.Type.NVARCHAR,
                                          exp.DataType.Type.CHAR, exp.DataType.Type.NCHAR, exp.DataType.Type.TEXT)


def _ident(name: str) -> exp.Identifier:
    quoted = name.startswith('"')
    return exp.to_identifier(name.strip('"'), quoted=quoted)
