"""Oracle PL/SQL -> PL/pgSQL (PostgreSQL / Aurora / AlloyDB / Cloud SQL / Azure Flexible Server).

PL/SQL already terminates statements with ';' and closes blocks explicitly (END IF, END LOOP),
so the body is cut into segments: statements, block headers (IF ... THEN, FOR ... LOOP) and
block closers. Each segment is converted on its own and re-indented.

Packages become a schema named after the package; constants are inlined, package variables
(session state) are kept in session settings (set_config / current_setting) and flagged.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .emit import Out, dollar_body, end, split_top
from .issues import ConvertedObject
from .lexer import STRING, VAR, WORD, Token, join, significant, tokenize
from .naming import Naming
from .objects import SourceObject
from .sqlxlate import Todo, Translator, todo_block
from .types import map_type

PRAGMA = "#variable_conflict use_column"
EXCEPTIONS = {
    "DUP_VAL_ON_INDEX": "unique_violation", "ZERO_DIVIDE": "division_by_zero", "VALUE_ERROR": "data_exception",
    "INVALID_NUMBER": "invalid_text_representation", "NO_DATA_FOUND": "no_data_found",
    "TOO_MANY_ROWS": "too_many_rows", "OTHERS": "others", "INVALID_CURSOR": "invalid_cursor_state",
}


@dataclass
class PackageInfo:
    owner: str
    name: str
    target_schema: str
    constants: dict[str, str] = field(default_factory=dict)  # lower name -> literal / expression
    variables: dict[str, str] = field(default_factory=dict)  # lower name -> pg type
    routines: set[str] = field(default_factory=set)


@dataclass
class Ctx:
    obj: ConvertedObject
    is_function: bool
    declare: list[str] = field(default_factory=list)
    cursors: set[str] = field(default_factory=set)
    collections: dict[str, str] = field(default_factory=dict)
    autonomous: bool = False
    pkg: PackageInfo | None = None
    frames: list[dict] = field(default_factory=lambda: [{"handler": False}])
    records: set[str] = field(default_factory=set)


class PlsqlConverter:
    def __init__(self, naming: Naming):
        self.naming = naming
        self.xl = Translator("oracle", naming)

    # ------------------------------------------------------------------ entry
    def convert_all(self, sources: list[SourceObject]) -> list[ConvertedObject]:
        specs = {s.fqn.lower(): s for s in sources if s.kind == "package" and not s.package_body}
        packages: dict[str, PackageInfo] = {}
        for key, spec in specs.items():
            packages[key] = self._package_spec(spec)
        # every package's routines are callable as pkg.name from anywhere
        for p in packages.values():
            for r in p.routines:
                self.xl.routines[f"{p.name.lower()}.{r}"] = f"{p.target_schema}.{self.naming.ident(r)}"
        out: list[ConvertedObject] = []
        for src in sources:
            if src.kind == "package" and not src.package_body:
                out.append(self._spec_object(src, packages[src.fqn.lower()]))
            elif src.kind == "package":
                pkg = packages.get(src.fqn.lower()) or self._package_spec(src)
                out += self._package_body(src, pkg)
            else:
                out.append(self.convert(src))
        return out

    def convert(self, src: SourceObject, pkg: PackageInfo | None = None) -> ConvertedObject:
        obj = ConvertedObject(src.kind, src.schema, src.name, src.file, src.line, src.text,
                              self.naming.schema(src.schema), self.naming.ident(src.name).strip('"'))
        try:
            if src.kind in ("procedure", "function"):
                toks = significant(tokenize(src.text))
                k = next(i for i, t in enumerate(toks) if t.is_kw("PROCEDURE", "FUNCTION"))
                obj.target_text = self._routine(src.text, obj, pkg)
                _ = k
            elif src.kind == "trigger":
                obj.target_text = self._trigger(src, obj)
            elif src.kind == "view":
                obj.target_text = self._view(src, obj)
            else:
                raise Todo("MC-UNSUPPORTED-SQL", f"{src.kind} objects are not converted")
        except Todo as e:
            obj.add(e.rule, str(e), src.line)
            obj.target_text = todo_block(e.rule, str(e), src.text, toplevel=True)
        return obj

    # ------------------------------------------------------------------ packages
    def _package_spec(self, spec: SourceObject) -> PackageInfo:
        pkg = PackageInfo(spec.schema, spec.name, self.naming.ident(spec.name).strip('"'))
        clean = re.sub(r"--[^\n]*|/\*.*?\*/", "", spec.text, flags=re.S)
        body = re.sub(r"^.*?\bPACKAGE\s+[\w.\"]+\s+(IS|AS)\b", "", clean, count=1, flags=re.I | re.S)
        body = re.sub(r"\bEND\b\s*\w*\s*;?\s*$", "", body.strip(), flags=re.I)
        for decl in _split_semis(body):
            d = decl.strip()
            m = re.match(r"(PROCEDURE|FUNCTION)\s+(\w+)", d, re.I)
            if m:
                pkg.routines.add(m.group(2).lower())
                continue
            m = re.match(r"(\w+)\s+CONSTANT\s+(.+?)\s*(?::=|\bDEFAULT\b)\s*(.+)$", d, re.I | re.S)
            if m:
                pkg.constants[m.group(1).lower()] = m.group(3).strip()
                continue
            m = re.match(r"(\w+)\s+(.+?)(?:\s*(?::=|\bDEFAULT\b)\s*(.+))?$", d, re.I | re.S)
            if m and not re.match(r"(TYPE|CURSOR|PRAGMA|SUBTYPE)\b", d, re.I):
                pkg.variables[m.group(1).lower()] = map_type(m.group(2), "oracle")[0]
        return pkg

    def _spec_object(self, spec: SourceObject, pkg: PackageInfo) -> ConvertedObject:
        obj = ConvertedObject("package", spec.schema, spec.name, spec.file, spec.line, spec.text,
                              pkg.target_schema, "(package)")
        obj.add("MC-PACKAGE", f"Package {spec.name} became schema {pkg.target_schema}", spec.line)
        lines = [f"-- Package {spec.fqn}: routines live in schema {pkg.target_schema}",
                 f"CREATE SCHEMA IF NOT EXISTS {pkg.target_schema};"]
        if pkg.constants:
            lines.append("-- Constants inlined at each use: " +
                         ", ".join(f"{k} = {v}" for k, v in pkg.constants.items()))
        for v, t in pkg.variables.items():
            obj.add("MC-PACKAGE-STATE", f"Package variable {v} kept in session setting "
                    f"'{pkg.target_schema}.{v}' (resets per session; text-typed)", spec.line)
            lines.append(f"-- Package variable {v} ({t}): session setting '{pkg.target_schema}.{v}'")
        obj.target_text = "\n".join(lines)
        obj.target_schema, obj.target_name = "", pkg.target_schema
        return obj

    def _package_body(self, body: SourceObject, pkg: PackageInfo) -> list[ConvertedObject]:
        text = re.sub(r"^.*?\bBODY\b\s+[\w.\"]+\s+(IS|AS)\b", "", body.text, count=1, flags=re.I | re.S)
        out = []
        for member, offset in _members(text):
            m = re.match(r"\s*(PROCEDURE|FUNCTION)\s+(\w+)", member, re.I)
            if not m:
                continue
            kind, name = m.group(1).lower(), m.group(2)
            pkg.routines.add(name.lower())
            src = SourceObject("oracle", kind, f"{body.schema}.{body.name}" if body.schema else body.name, name,
                               member.strip(), body.file, body.line + offset)
            obj = ConvertedObject(kind, src.schema, name, src.file, src.line, src.text, pkg.target_schema,
                                  self.naming.ident(name).strip('"'))
            for r in pkg.routines:
                self.xl.routines[r] = f"{pkg.target_schema}.{self.naming.ident(r)}"
            try:
                obj.target_text = self._routine(member, obj, pkg)
            except Todo as e:
                obj.add(e.rule, str(e), src.line)
                obj.target_text = todo_block(e.rule, str(e), member, toplevel=True)
            for r in pkg.routines:
                self.xl.routines.pop(r, None)
            out.append(obj)
        return out

    # ------------------------------------------------------------------ routines
    def _routine(self, text: str, obj: ConvertedObject, pkg: PackageInfo | None) -> str:
        toks = tokenize(text)
        sig = [i for i, t in enumerate(toks) if not t.trivia]
        k = next(j for j, i in enumerate(sig) if toks[i].is_kw("PROCEDURE", "FUNCTION"))
        is_function = toks[sig[k]].upper == "FUNCTION"
        # header: up to IS/AS at depth 0
        depth, j = 0, k + 1
        while j < len(sig):
            t = toks[sig[j]]
            if t.text == "(":
                depth += 1
            elif t.text == ")":
                depth -= 1
            elif depth == 0 and t.is_kw("IS", "AS"):
                break
            j += 1
        header = join(toks[sig[k]: sig[j]])
        begin = next((x for x in range(j + 1, len(sig)) if toks[sig[x]].is_kw("BEGIN")), None)
        if begin is None:
            raise Todo("MC-PARSE", "No BEGIN found")
        decl_text = join(toks[sig[j] + 1: sig[begin]])
        stop = _block_end(toks, sig, begin)
        body_toks = toks[sig[begin] + 1: sig[stop]]

        ctx = Ctx(obj=obj, is_function=is_function, pkg=pkg)
        self.xl.string_vars, self.xl.date_vars = set(), set()
        params, returns = self._header(header, obj, ctx)
        self._declarations(decl_text, ctx)
        out = Out(depth=1)
        self._body(body_toks, out, ctx)
        if ctx.autonomous:
            obj.add("MC-AUTONOMOUS", "PRAGMA AUTONOMOUS_TRANSACTION: this routine now runs in the caller's "
                    "transaction; its writes roll back with the caller")
        name = f"{obj.target_schema}.{obj.target_name}" if obj.target_schema else obj.target_name
        sig_txt = ",\n    ".join(params)
        sig_txt = f"(\n    {sig_txt}\n)" if params else "()"
        if is_function:
            hdr = f"CREATE OR REPLACE FUNCTION {name}{sig_txt}\nRETURNS {returns}\nLANGUAGE plpgsql"
        else:
            hdr = f"CREATE OR REPLACE PROCEDURE {name}{sig_txt}\nLANGUAGE plpgsql"
        declare = ctx.declare + [f"{r} record;" for r in sorted(ctx.records)]
        return dollar_body(hdr, declare, out.text() or "    NULL;", pragma=PRAGMA)

    def _header(self, header: str, obj: ConvertedObject, ctx: Ctx) -> tuple[list[str], str]:
        returns = "void"
        m = re.search(r"\bRETURN\s+(.+?)\s*(\b(DETERMINISTIC|PIPELINED|PARALLEL_ENABLE|RESULT_CACHE|AUTHID)\b.*)?$",
                      header, re.I | re.S)
        if m and ctx.is_function:
            returns = map_type(m.group(1), "oracle")[0]
            header = header[: m.start()]
        pm = re.search(r"\((.*)\)", header, re.S)
        params = []
        for part in split_top(pm.group(1)) if pm else []:
            p = re.match(r"(\w+)\s+(?:(IN\s+OUT|IN|OUT)\s+)?(?:NOCOPY\s+)?(.+?)(?:\s*(?::=|\bDEFAULT\b)\s*(.+))?$",
                         part.strip(), re.I | re.S)
            if not p:
                raise Todo("MC-PARSE", f"Parameter: {part}")
            name = p.group(1).lower()
            mode = (p.group(2) or "IN").upper().replace("  ", " ")
            pg_type, _ = map_type(p.group(3), "oracle")
            self._track(name, pg_type)
            prefix = ""
            if mode != "IN":
                prefix = "OUT " if ctx.is_function and mode == "OUT" else "INOUT "
            default = ""
            if p.group(4):
                default = f" DEFAULT {self.xl.expression(p.group(4), obj, None, {})}"
            elif mode != "IN" and not ctx.is_function:
                default = " DEFAULT NULL"
            params.append(f"{prefix}{name} {pg_type}{default}")
        return params, returns

    def _track(self, name: str, pg_type: str) -> None:
        t = pg_type.lower()
        if t.startswith(("varchar", "char", "text")):
            self.xl.string_vars.add(name)
        if t.startswith(("timestamp", "date")):
            self.xl.date_vars.add(name)

    def _declarations(self, text: str, ctx: Ctx) -> None:
        obj = ctx.obj
        for d in _split_semis(text):
            d = d.strip()
            if not d:
                continue
            if re.match(r"PRAGMA\s+AUTONOMOUS_TRANSACTION", d, re.I):
                ctx.autonomous = True
                continue
            if re.match(r"PRAGMA\b", d, re.I):
                raise Todo("MC-UNSUPPORTED-SQL", d)
            m = re.match(r"CURSOR\s+(\w+)\s*(\((.*?)\))?\s+(?:RETURN\s+\S+\s+)?IS\s+(.+)$", d, re.I | re.S)
            if m:
                ctx.cursors.add(m.group(1).lower())
                obj.add("MC-CURSOR", f"Cursor {m.group(1)}")
                args = ""
                if m.group(3):
                    args = "(" + ", ".join(
                        f"{a.split()[0]} {map_type(' '.join(a.split()[1:]).replace('IN ', ''), 'oracle')[0]}"
                        for a in split_top(m.group(3))) + ")"
                sql = self._sql(m.group(4), ctx, None)
                ctx.declare.append(f"{m.group(1).lower()} CURSOR{args} FOR {sql};")
                continue
            m = re.match(r"TYPE\s+(\w+)\s+IS\s+(TABLE|VARRAY\s*\(\s*\d+\s*\))\s+OF\s+(.+?)(\s+INDEX\s+BY\s+.+)?$", d,
                         re.I | re.S)
            if m:
                ctx.collections[m.group(1).lower()] = map_type(m.group(3), "oracle")[0] + "[]"
                obj.add("MC-BULK", f"Collection type {m.group(1)} became an array")
                continue
            if re.match(r"(TYPE|SUBTYPE)\b", d, re.I):
                raise Todo("MC-UNSUPPORTED-SQL", f"Type declaration: {d[:80]}")
            m = re.match(r"(\w+)\s+EXCEPTION$", d, re.I)
            if m:
                raise Todo("MC-UNSUPPORTED-SQL", f"User exception {m.group(1)}: use RAISE ... USING ERRCODE")
            m = re.match(r"(\w+)\s+(CONSTANT\s+)?(.+?)(\s+NOT\s+NULL)?(?:\s*(?::=|\bDEFAULT\b)\s*(.+))?$", d,
                         re.I | re.S)
            if not m:
                raise Todo("MC-PARSE", f"Declaration: {d[:80]}")
            name, typ = m.group(1).lower(), m.group(3).strip()
            pg_type = ctx.collections.get(typ.lower()) or map_type(typ, "oracle")[0]
            self._track(name, pg_type)
            init = f" := {self._expr(m.group(5), ctx, None)}" if m.group(5) else ""
            const = "CONSTANT " if m.group(2) else ""
            nn = " NOT NULL" if m.group(4) else ""
            ctx.declare.append(f"{name} {const}{pg_type}{nn}{init};")

    # ------------------------------------------------------------------ body
    def _body(self, toks: list[Token], out: Out, ctx: Ctx) -> None:
        for seg, line in _segments(toks):
            try:
                self._segment(seg, line, out, ctx)
            except Todo as e:
                ctx.obj.add(e.rule, str(e), line, seg)
                out.raw(todo_block(e.rule, str(e), seg))

    def _segment(self, seg: str, line: int, out: Out, ctx: Ctx) -> None:
        obj = ctx.obj
        s = seg.strip()
        if s.startswith(("--", "/*")):
            out.add(s)
            return
        up = s.upper()
        first = up.split()[0] if up else ""
        # ---- block structure
        if first == "IF" and up.endswith("THEN"):
            out.add(f"IF {self._cond(s[2:-4], ctx, line)} THEN")
            out.depth += 1
            return
        if first == "ELSIF":
            out.depth -= 1
            out.add(f"ELSIF {self._cond(s[5:-4], ctx, line)} THEN")
            out.depth += 1
            return
        if up == "ELSE":
            out.depth -= 1
            out.add("ELSE")
            out.depth += 1
            return
        if re.fullmatch(r"END\s+(IF|LOOP|CASE)", up):
            out.depth -= 1
            out.add(f"{s.upper()};")
            return
        if up == "LOOP":
            out.add("LOOP")
            out.depth += 1
            return
        if first in ("FOR", "WHILE") and up.endswith("LOOP"):
            out.add(self._loop_header(s, ctx, line))
            out.depth += 1
            return
        if up in ("BEGIN", "DECLARE"):
            if up == "DECLARE":
                raise Todo("MC-UNSUPPORTED-SQL", "Nested DECLARE block")
            out.add("BEGIN")
            out.depth += 1
            ctx.frames.append({"handler": False})
            return
        if up == "EXCEPTION":
            out.depth -= 1
            out.add("EXCEPTION")
            out.depth += 1
            ctx.frames[-1]["exception"] = True
            return
        if first == "WHEN" and up.endswith("THEN") and ctx.frames[-1].get("exception"):
            if ctx.frames[-1]["handler"]:
                out.depth -= 1
            names = [n.strip() for n in re.split(r"\bOR\b", s[4:-4], flags=re.I)]
            mapped = []
            for n in names:
                if n.upper() not in EXCEPTIONS:
                    raise Todo("MC-UNSUPPORTED-SQL", f"Exception {n}")
                mapped.append(EXCEPTIONS[n.upper()])
            out.add(f"WHEN {' OR '.join(mapped)} THEN")
            out.depth += 1
            ctx.frames[-1]["handler"] = True
            return
        if re.fullmatch(r"END(\s+\w+)?", up):
            if ctx.frames[-1]["handler"]:
                out.depth -= 1
            out.depth -= 1
            out.add("END;")
            if len(ctx.frames) > 1:
                ctx.frames.pop()
            return
        if first == "CASE":
            raise Todo("MC-UNSUPPORTED-SQL", "CASE statement: rewrite with IF / ELSIF")
        # ---- statements
        if re.match(r"\w+\s*%\s*(NOT)?FOUND", s):
            raise Todo("MC-PARSE", s)
        if first in ("FORALL",) or "BULK COLLECT" in up:
            raise Todo("MC-BULK", "BULK COLLECT / FORALL: rewrite as one set-based statement")
        if first == "NULL":
            out.add("NULL;")
            return
        if first == "EXIT" or first == "CONTINUE":
            m = re.match(r"(EXIT|CONTINUE)(?:\s+WHEN\s+(.+))?$", s, re.I | re.S)
            out.add(f"{m.group(1).upper()} WHEN {self._cond(m.group(2), ctx, line)};" if m.group(2)
                    else f"{m.group(1).upper()};")
            return
        if first == "RETURN":
            expr = s[6:].strip()
            out.add(f"RETURN {self._expr(expr, ctx, line)};" if expr and ctx.is_function else "RETURN;")
            return
        if first == "RAISE":
            if up == "RAISE":
                out.add("RAISE;")
                return
            raise Todo("MC-UNSUPPORTED-SQL", f"{s}: user-defined exceptions")
        if up.startswith("RAISE_APPLICATION_ERROR"):
            obj.add("MC-RAISE", "RAISE_APPLICATION_ERROR became RAISE EXCEPTION (ORA code kept in HINT)", line)
            args = split_top(s[s.index("(") + 1: s.rindex(")")])
            code = args[0].strip().lstrip("-")
            msg = self._expr(args[1], ctx, line)
            out.add(f"RAISE EXCEPTION USING ERRCODE = 'P0001', MESSAGE = {msg}, HINT = 'ORA-{code}';")
            return
        if up.startswith("DBMS_OUTPUT."):
            obj.add("MC-OUTPUT", "DBMS_OUTPUT became RAISE NOTICE", line)
            m = re.match(r"DBMS_OUTPUT\.PUT(?:_LINE)?\s*\((.*)\)\s*$", s, re.I | re.S)
            if m:
                out.add(f"RAISE NOTICE '%', {self._expr(m.group(1), ctx, line)};")
            else:
                out.add(f"-- {s} (removed)")
            return
        if first in ("COMMIT", "ROLLBACK", "SAVEPOINT"):
            if first == "SAVEPOINT" or "TO" in up.split():
                raise Todo("MC-TXN-CONTROL", "Savepoints are not available in PL/pgSQL")
            if ctx.autonomous:
                out.add(f"-- {s} (removed: autonomous transaction not available, see MC-AUTONOMOUS)")
                return
            if ctx.is_function:
                raise Todo("MC-FUNC-TXN", f"{first} inside a function")
            obj.add("MC-TXN-CONTROL", f"{first}: call this procedure outside an explicit transaction", line)
            out.add(f"{first};")
            return
        if first == "EXECUTE" and up.startswith("EXECUTE IMMEDIATE"):
            return self._execute_immediate(s[17:].strip(), out, ctx, line)
        if first == "OPEN":
            m = re.match(r"OPEN\s+(\w+)\s+FOR\s+(.+?)(?:\s+USING\s+(.+))?$", s, re.I | re.S)
            if m:
                q = m.group(2).strip()
                using = f" USING {', '.join(self._expr(a, ctx, line) for a in split_top(m.group(3)))}" \
                    if m.group(3) else ""
                if re.match(r"(SELECT|WITH)\b", q, re.I):
                    out.add(f"OPEN {m.group(1).lower()} FOR {self._sql(q, ctx, line)}{using};")
                else:
                    obj.add("MC-DYNAMIC-SQL", "OPEN ... FOR <dynamic SQL>", line, s)
                    out.add(f"OPEN {m.group(1).lower()} FOR EXECUTE {self._expr(q, ctx, line)}{using};")
                return
            out.add(end(s.lower() if re.fullmatch(r"OPEN\s+\w+", s, re.I) else self._call_like(s, "OPEN", ctx)))
            return
        if first in ("FETCH", "CLOSE"):
            out.add(end(_lower_words(s)))
            return
        if first in ("SELECT", "WITH"):
            sql = self._sql(s, ctx, line)
            if re.search(r"\bINTO\b", sql, re.I):
                sql = re.sub(r"\bINTO\s+(?!STRICT\b)", "INTO STRICT ", sql, count=1, flags=re.I)
                obj.add("MC-SELECT-INTO-STRICT", "SELECT INTO STRICT keeps NO_DATA_FOUND / TOO_MANY_ROWS", line)
            out.add(end(sql))
            return
        if first in ("INSERT", "UPDATE", "DELETE", "MERGE"):
            out.add(end(self._sql(s, ctx, line)))
            return
        m = re.match(r"([\w.$#]+(?:\s*\([^()]*\))?)\s*:=\s*(.+)$", s, re.S)
        if m:
            return self._assign(m.group(1).strip(), m.group(2).strip(), out, ctx, line)
        if first == "GOTO":
            raise Todo("MC-GOTO", "GOTO")
        if re.match(r"[\w.$#\"]+\s*(\(.*\))?$", s, re.S):
            out.add(end(self._call(s, ctx, line)))
            return
        raise Todo("MC-UNSUPPORTED-SQL", f"Statement not recognised: {s[:60]}")

    def _loop_header(self, s: str, ctx: Ctx, line: int) -> str:
        if s.upper().startswith("WHILE"):
            return f"WHILE {self._cond(s[5:-4], ctx, line)} LOOP"
        m = re.match(r"FOR\s+(\w+)\s+IN\s+(REVERSE\s+)?(.+)\s+LOOP$", s, re.I | re.S)
        if not m:
            raise Todo("MC-PARSE", "FOR loop header")
        var, rev, what = m.group(1).lower(), m.group(2) or "", m.group(3).strip()
        rng = re.match(r"(.+?)\s*\.\.\s*(.+)$", what, re.S)
        if rng:
            return f"FOR {var} IN {rev.upper()}{self._expr(rng.group(1), ctx, line)} .. " \
                   f"{self._expr(rng.group(2), ctx, line)} LOOP"
        cur = re.match(r"(\w+)\s*(\(.*\))?$", what, re.S)
        if cur and cur.group(1).lower() in ctx.cursors:
            args = f"({', '.join(self._expr(a, ctx, line) for a in split_top(cur.group(2)[1:-1]))})" \
                if cur.group(2) else ""
            return f"FOR {var} IN {cur.group(1).lower()}{args} LOOP"
        if what.startswith("(") and what.endswith(")"):
            ctx.records.add(var)
            return f"FOR {var} IN {self._sql(what[1:-1], ctx, line)} LOOP"
        raise Todo("MC-PARSE", f"FOR loop over {what[:40]}")

    def _assign(self, target: str, expr: str, out: Out, ctx: Ctx, line: int) -> None:
        if re.fullmatch(r"SQL\s*%\s*ROWCOUNT", expr, re.I):
            ctx.obj.add("MC-ROWCOUNT", "SQL%ROWCOUNT became GET DIAGNOSTICS", line)
            out.add(f"GET DIAGNOSTICS {target.lower()} = ROW_COUNT;")
            return
        if "(" in target:
            raise Todo("MC-BULK", f"Collection element assignment {target}")
        pkg = ctx.pkg
        if pkg and target.lower() in pkg.variables:
            ctx.obj.add("MC-PACKAGE-STATE", f"Package variable {target} written to a session setting", line)
            out.add(f"PERFORM set_config('{pkg.target_schema}.{target.lower()}', "
                    f"CAST({self._expr(expr, ctx, line)} AS text), false);")
            return
        lit = re.fullmatch(r"'((?:[^']|'')*)'", expr, re.S)
        if lit and re.match(r"\s*(SELECT|INSERT|UPDATE|DELETE|WITH)\b", lit.group(1), re.I):
            out.add(f"{target.lower()} := {self._dynamic_literal(lit.group(1), ctx, line)};")
            return
        out.add(f"{target.lower()} := {self._expr(expr, ctx, line)};")

    def _dynamic_literal(self, sql: str, ctx: Ctx, line: int) -> str:
        """Convert SQL held in a string literal; :binds become $1, $2 ..."""
        ctx.obj.add("MC-DYNAMIC-SQL", "SQL text in a string literal converted; binds became $n", line, sql)
        binds: list[str] = []

        def repl(m: re.Match[str]) -> str:
            if m.group(1).lower() not in binds:
                binds.append(m.group(1).lower())
            return f"migconv_bind_{binds.index(m.group(1).lower()) + 1}"

        inner = re.sub(r":(\w+)", repl, sql.replace("''", "'"))
        try:
            conv = self.xl.statement(inner, ctx.obj, line, {})
        except Todo as e:
            ctx.obj.add(e.rule, f"In dynamic SQL: {e}", line, sql)
            conv = inner
        conv = re.sub(r"migconv_bind_(\d+)", r"$\1", conv)
        return "'" + conv.replace("'", "''") + "'"

    def _execute_immediate(self, rest: str, out: Out, ctx: Ctx, line: int) -> None:
        ctx.obj.add("MC-DYNAMIC-SQL", "EXECUTE IMMEDIATE became EXECUTE", line, rest)
        m = re.match(r"(.+?)(?:\s+INTO\s+(.+?))?(?:\s+USING\s+(.+))?$", rest, re.I | re.S)
        q, into, using = m.group(1), m.group(2), m.group(3)
        lit = re.fullmatch(r"'((?:[^']|'')*)'", q.strip(), re.S)
        qtxt = self._dynamic_literal(lit.group(1), ctx, line) if lit else self._expr(q, ctx, line)
        sql = f"EXECUTE {qtxt}"
        if into:
            sql += f" INTO {', '.join(v.strip().lower() for v in split_top(into))}"
        if using:
            args = [re.sub(r"^\s*(IN\s+OUT|IN|OUT)\s+", "", a, flags=re.I) for a in split_top(using)]
            sql += f" USING {', '.join(self._expr(a, ctx, line) for a in args)}"
        out.add(sql + ";")

    def _call(self, s: str, ctx: Ctx, line: int) -> str:
        m = re.match(r"([\w.$#\"]+)\s*(?:\((.*)\))?$", s, re.S)
        name, args = m.group(1), m.group(2)
        target = self._routine_name(name)
        pargs = []
        for a in split_top(args) if args and args.strip() else []:
            nm = re.match(r"(\w+)\s*=>\s*(.+)$", a, re.S)
            if nm:
                pargs.append(f"{nm.group(1).lower()} => {self._expr(nm.group(2), ctx, line)}")
            else:
                pargs.append(self._expr(a, ctx, line))
        return f"CALL {target}({', '.join(pargs)})"

    def _call_like(self, s: str, kw: str, ctx: Ctx) -> str:
        return _lower_words(s)

    def _routine_name(self, name: str) -> str:
        low = name.lower().replace('"', "")
        if low in self.xl.routines:
            return self.xl.routines[low]
        parts = low.split(".")
        if len(parts) >= 2 and ".".join(parts[-2:]) in self.xl.routines:
            return self.xl.routines[".".join(parts[-2:])]
        if len(parts) == 2:
            return self.naming.qualified(parts[0], parts[1])
        if len(parts) == 3:  # owner.package.routine
            return f"{self.naming.ident(parts[1])}.{self.naming.ident(parts[2])}"
        return self.naming.ident(low)

    # ------------------------------------------------------------------ text-level helpers
    def _prep(self, text: str, ctx: Ctx) -> str:
        """Package constants / variables, cursor attributes, trigger predicates."""
        text = re.sub(r"\b\w+\s*%\s*NOTFOUND\b", "NOT FOUND", text, flags=re.I)
        text = re.sub(r"\b\w+\s*%\s*FOUND\b", "FOUND", text, flags=re.I)
        if re.search(r"%\s*(ROWCOUNT|ISOPEN)\b", text, re.I):
            raise Todo("MC-ROWCOUNT", "%ROWCOUNT / %ISOPEN outside an assignment")
        text = re.sub(r"\bINSERTING\b", "TG_OP = 'INSERT'", text, flags=re.I)
        text = re.sub(r"\bUPDATING\b", "TG_OP = 'UPDATE'", text, flags=re.I)
        text = re.sub(r"\bDELETING\b", "TG_OP = 'DELETE'", text, flags=re.I)
        text = re.sub(r"\bSQLCODE\b", "SQLSTATE", text, flags=re.I)
        pkg = ctx.pkg
        if not pkg:
            return text
        toks = tokenize(text)
        prev = None
        for t in toks:
            if t.kind == WORD and not (prev is not None and prev.text == "."):
                low = t.text.lower()
                if low in pkg.constants:
                    t.text = f"({pkg.constants[low]})"
                elif low in pkg.variables:
                    ctx.obj.add("MC-PACKAGE-STATE", f"Package variable {t.text} read from a session setting")
                    t.text = (f"CAST(NULLIF(current_setting('{pkg.target_schema}.{low}', true), '') "
                              f"AS {pkg.variables[low]})")
            if not t.trivia:
                prev = t
        return join(toks)

    def _expr(self, text: str, ctx: Ctx, line: int | None) -> str:
        self._division(text, ctx, line)
        return self.xl.expression(self._prep(text, ctx), ctx.obj, line, {})

    def _cond(self, text: str, ctx: Ctx, line: int | None) -> str:
        t = self._prep(text.strip(), ctx)
        if t.upper() in ("FOUND", "NOT FOUND"):
            return t.upper()
        return self.xl.condition(t, ctx.obj, line, {})

    def _sql(self, text: str, ctx: Ctx, line: int | None) -> str:
        self._division(text, ctx, line)
        return self.xl.statement(self._prep(text, ctx), ctx.obj, line, {})

    @staticmethod
    def _division(text: str, ctx: Ctx, line: int | None) -> None:
        if re.search(r"[\w)]\s*/\s*[\w(]", text):
            ctx.obj.add("MC-INT-DIVISION", "Division keeps Oracle decimal semantics (CAST AS NUMERIC)", line)

    # ------------------------------------------------------------------ triggers / views
    def _trigger(self, src: SourceObject, obj: ConvertedObject) -> str:
        m = re.search(
            r"\bTRIGGER\s+[\w.\"]+\s+(BEFORE|AFTER|INSTEAD\s+OF)\s+(.+?)\s+ON\s+([\w.\"]+)"
            r"(\s+REFERENCING\s+.+?)?(\s+FOR\s+EACH\s+ROW)?(\s+WHEN\s*\((.+?)\))?\s+(DECLARE\b|BEGIN\b)",
            src.text, re.I | re.S)
        if not m:
            raise Todo("MC-PARSE", "Could not parse trigger header")
        timing = m.group(1).upper()
        if timing.startswith("INSTEAD"):
            raise Todo("MC-UNSUPPORTED-SQL", "INSTEAD OF trigger")
        if m.group(4):
            raise Todo("MC-UNSUPPORTED-SQL", "REFERENCING clause: rename NEW/OLD usages")
        events = re.sub(r"\bOF\s+([\w\s,]+?)(?=\s+OR\b|$)",
                        lambda x: "OF " + ", ".join(self.naming.ident(c.strip()) for c in x.group(1).split(",")),
                        m.group(2).strip(), flags=re.I)
        parts = m.group(3).replace('"', "").split(".")
        table = self.naming.qualified(*(parts if len(parts) == 2 else [src.schema, parts[0]]))
        row = bool(m.group(5))
        fn = f"{obj.target_schema}.{obj.target_name}_fn" if obj.target_schema else f"{obj.target_name}_fn"
        body_text = src.text[m.start(8):]
        wrapped = f"PROCEDURE migconv_trigger IS {body_text[7:] if body_text.upper().startswith('DECLARE') else body_text}"
        ctx_obj = obj
        inner = self._routine(wrapped, ctx_obj, None)
        body = inner.split("AS $$", 1)[1].rsplit("$$;", 1)[0]
        if row and timing == "BEFORE":
            ret = "    IF TG_OP = 'DELETE' THEN\n        RETURN OLD;\n    END IF;\n    RETURN NEW;"
        else:
            ret = "    RETURN NULL;"
        body = re.sub(r"\nEND;\s*$", f"\n{ret}\nEND;\n", body.rstrip() + "\n")
        func = f"CREATE OR REPLACE FUNCTION {fn}()\nRETURNS trigger\nLANGUAGE plpgsql\nAS $${body}$$;"
        when = f"\nWHEN ({self.xl.condition(m.group(7), obj, src.line, {})})" if m.group(7) else ""
        each = "FOR EACH ROW" if row else "FOR EACH STATEMENT"
        obj.add("MC-TRIGGER", "Trigger split into a trigger function and CREATE TRIGGER")
        trig = (f"DROP TRIGGER IF EXISTS {obj.target_name} ON {table};\n"
                f"CREATE TRIGGER {obj.target_name}\n{timing} {events.upper()} ON {table}\n{each}{when}\n"
                f"EXECUTE FUNCTION {fn}();")
        return func + "\n\n" + trig

    def _view(self, src: SourceObject, obj: ConvertedObject) -> str:
        m = re.search(r"\bVIEW\s+[\w.\"]+\s*(\([^)]*\))?\s+AS\s+(.+)$", src.text, re.I | re.S)
        if not m:
            raise Todo("MC-PARSE", "Could not parse view")
        q = re.sub(r"\s+WITH\s+(READ\s+ONLY|CHECK\s+OPTION)\s*;?\s*$", "", m.group(2).strip(), flags=re.I)
        sql = self.xl.statement(q.rstrip(";"), obj, src.line, {})
        return f"CREATE OR REPLACE VIEW {obj.target_schema}.{obj.target_name} AS\n{sql};"


# ---------------------------------------------------------------------- tokens -> segments
def _split_semis(text: str) -> list[str]:
    return [p for p in split_top(text, ";") if p.strip()]


def _lower_words(s: str) -> str:
    toks = tokenize(s)
    for t in toks:
        if t.kind in (WORD, VAR) and not t.text.startswith(":"):
            t.text = t.text.lower() if t.upper not in ("FETCH", "INTO", "CLOSE", "OPEN", "NEXT", "FROM") else t.upper
    return join(toks)


def _block_end(toks: list[Token], sig: list[int], begin: int) -> int:
    depth = 0
    k = begin
    while k < len(sig):
        t = toks[sig[k]]
        u = t.upper if t.kind == WORD else ""
        prev = toks[sig[k - 1]].upper if k > 0 and toks[sig[k - 1]].kind == WORD else ""
        if u == "BEGIN" or u in ("IF", "LOOP", "CASE") and prev != "END":
            depth += 1
        elif u == "END":
            nxt = toks[sig[k + 1]].upper if k + 1 < len(sig) and toks[sig[k + 1]].kind == WORD else ""
            depth -= 1
            if nxt in ("IF", "LOOP", "CASE"):
                k += 1
            elif depth == 0:
                return k
        k += 1
    return len(sig) - 1


def _members(text: str) -> list[tuple[str, int]]:
    """Split a package body into PROCEDURE / FUNCTION members (text, line offset)."""
    toks = tokenize(text)
    sig = [i for i, t in enumerate(toks) if not t.trivia]
    out = []
    k = 0
    while k < len(sig):
        t = toks[sig[k]]
        if t.is_kw("PROCEDURE", "FUNCTION"):
            begin = next((x for x in range(k + 1, len(sig)) if toks[sig[x]].is_kw("BEGIN")), None)
            if begin is None:
                break
            stop = _block_end(toks, sig, begin)
            k2 = stop
            while k2 + 1 < len(sig) and toks[sig[k2 + 1]].text != ";":
                k2 += 1
            last = sig[min(k2 + 1, len(sig) - 1)]
            out.append((join(toks[sig[k]: last + 1]), t.line - 1))
            k = k2 + 2
            continue
        k += 1
    return out


def _segments(toks: list[Token]) -> list[tuple[str, int]]:
    segs: list[tuple[str, int]] = []
    cur: list[Token] = []
    depth = case = 0

    def flush(include: Token | None = None) -> None:
        nonlocal cur, depth, case
        if include is not None:
            cur.append(include)
        text = join(cur).strip()
        if text:
            line = next((t.line for t in cur if not t.trivia), 0)
            segs.append((text, line))
        cur, depth, case = [], 0, 0

    for t in toks:
        if t.trivia:
            if cur:
                cur.append(t)
            elif t.kind != "space":
                segs.append((t.text, t.line))  # comment between statements
            continue
        sig_cur = [x for x in cur if not x.trivia]
        first = sig_cur[0].upper if sig_cur and sig_cur[0].kind == WORD else ""
        if not sig_cur and t.kind == WORD and t.upper in ("ELSE", "BEGIN", "EXCEPTION", "LOOP", "DECLARE"):
            segs.append((t.upper, t.line))
            continue
        if t.text == ";" and depth == 0:
            flush()
            continue
        if t.text == "(":
            depth += 1
        elif t.text == ")":
            depth -= 1
        elif t.kind == WORD:
            u = t.upper
            if u == "CASE" and first != "END":
                case += 1
            elif u == "END" and case and first != "END":
                case -= 1
            elif u == "THEN" and depth == 0 and not case and first in ("IF", "ELSIF", "WHEN") or u == "LOOP" and depth == 0 and first in ("FOR", "WHILE") and \
                    not (sig_cur and sig_cur[-1].upper == "END"):
                flush(t)
                continue
        cur.append(t)
    flush()
    return segs


_ = STRING
