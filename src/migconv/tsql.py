"""T-SQL (SQL Server) -> PL/pgSQL (PostgreSQL / Aurora / AlloyDB / Cloud SQL / Azure Flexible Server).

T-SQL has no mandatory statement terminator, so statements are delimited by keywords:
a statement ends where the next statement keyword starts at parenthesis depth 0 and
outside CASE ... END, unless that keyword is a legal continuation (INSERT ... SELECT,
UPDATE ... SET, UNION SELECT, table hints WITH (...), MERGE ... ;).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .emit import IND, Out, dollar_body, end, insert_into, split_top
from .issues import ConvertedObject
from .lexer import COMMENT, QIDENT, STRING, VAR, WORD, Token, join, tokenize, unquote
from .naming import Naming
from .objects import SourceObject
from .sqlxlate import Todo, Translator, todo_block
from .types import map_type

STARTS = {
    "SELECT", "INSERT", "UPDATE", "DELETE", "MERGE", "DECLARE", "SET", "IF", "ELSE", "WHILE", "BEGIN", "END",
    "RETURN", "EXEC", "EXECUTE", "PRINT", "RAISERROR", "THROW", "COMMIT", "ROLLBACK", "OPEN", "FETCH", "CLOSE",
    "DEALLOCATE", "TRUNCATE", "WITH", "BREAK", "CONTINUE", "GOTO", "CREATE", "DROP", "SAVE", "WAITFOR",
}
DML = {"SELECT", "INSERT", "UPDATE", "DELETE", "MERGE", "WITH", "TRUNCATE"}


# ---------------------------------------------------------------------- syntax tree
@dataclass
class Stmt:
    kind: str  # first keyword
    toks: list[Token]
    line: int

    @property
    def text(self) -> str:
        return join(self.toks).strip()


@dataclass
class Comment:
    text: str


@dataclass
class If:
    cond: list[Token]
    then: list
    other: list | None
    line: int


@dataclass
class While:
    cond: list[Token]
    body: list
    line: int


@dataclass
class TryCatch:
    body: list
    handler: list
    line: int


@dataclass
class Block:
    body: list = field(default_factory=list)


# ---------------------------------------------------------------------- parser
class Parser:
    def __init__(self, toks: list[Token]):
        self.toks = toks
        self.sig = [i for i, t in enumerate(toks) if not t.trivia]
        self.p = 0  # index into self.sig

    def tok(self, k: int = 0) -> Token | None:
        j = self.p + k
        return self.toks[self.sig[j]] if j < len(self.sig) else None

    def kw(self, k: int = 0) -> str:
        t = self.tok(k)
        return t.upper if t is not None and t.kind == WORD else ""

    def eof(self) -> bool:
        return self.p >= len(self.sig)

    def raw(self, a: int, b: int) -> list[Token]:
        """Raw tokens (with trivia) between significant positions a (inclusive) and b (exclusive)."""
        if a >= b:
            return []
        return self.toks[self.sig[a]: self.sig[b - 1] + 1]

    def comments_before(self) -> list[Comment]:
        if self.eof():
            return []
        lo = self.sig[self.p - 1] + 1 if self.p > 0 else 0
        hi = self.sig[self.p]
        return [Comment(t.text) for t in self.toks[lo:hi] if t.kind == COMMENT]

    # -- blocks
    def block(self) -> list:
        """Statements up to (not including) the closing END, or to the end of input."""
        out: list = []
        while not self.eof():
            if self.kw() == "END":
                break
            out += self.comments_before()
            node = self.statement()
            if node is not None:
                out.append(node)
        return out

    def statement(self):
        t = self.tok()
        if t is None:
            return None
        if t.text == ";":
            self.p += 1
            return None
        w = self.kw()
        line = t.line
        if w == "BEGIN":
            nxt = self.kw(1)
            if nxt == "TRY":
                self.p += 2
                body = self.block()
                self._expect("END", "TRY")
                self._expect("BEGIN", "CATCH")
                handler = self.block()
                self._expect("END", "CATCH")
                return TryCatch(body, handler, line)
            if nxt in ("TRAN", "TRANSACTION", "DISTRIBUTED"):
                return self.simple()
            self.p += 1
            body = self.block()
            if self.kw() == "END":
                self.p += 1
            return Block(body)
        if w == "IF":
            self.p += 1
            cond = self.condition()
            then = self._single()
            other = None
            while not self.eof() and self.tok().text == ";":
                self.p += 1
            if self.kw() == "ELSE":
                self.p += 1
                other = self._single()
            return If(cond, then, other, line)
        if w == "WHILE":
            self.p += 1
            cond = self.condition()
            return While(cond, self._single(), line)
        return self.simple()

    def _single(self) -> list:
        comments = self.comments_before()
        node = self.statement()
        if isinstance(node, Block):
            return comments + node.body
        return comments + ([node] if node is not None else [])

    def _expect(self, *words: str) -> None:
        for w in words:
            if self.kw() == w:
                self.p += 1

    def condition(self) -> list[Token]:
        a = self.p
        depth = case = 0
        while not self.eof():
            t = self.tok()
            if t.text == "(":
                depth += 1
            elif t.text == ")":
                depth -= 1
            elif t.kind == WORD:
                u = t.upper
                if u == "CASE":
                    case += 1
                elif u == "END" and case:
                    case -= 1
                elif depth == 0 and not case and u in STARTS:
                    break
            self.p += 1
        return self.raw(a, self.p)

    def simple(self) -> Stmt:
        a = self.p
        first = self.kw()
        line = self.tok().line
        kind = first
        self.p += 1
        if first == "BEGIN":
            self.p += 1  # BEGIN TRAN
        depth = case = 0
        used: set[str] = set()
        until_semicolon = first == "MERGE"
        prev = self.tok(-1)
        while not self.eof():
            t = self.tok()
            if t.text == "(":
                depth += 1
            elif t.text == ")":
                depth -= 1
            elif t.text == ";" and depth == 0:
                break
            elif t.kind == WORD and depth == 0:
                u = t.upper
                if u == "CASE":
                    case += 1
                elif u == "END" and case:
                    case -= 1
                elif not case and not until_semicolon and u in STARTS and not self._continues(kind, u, prev, used):
                    break
                if u in ("SELECT", "SET", "VALUES", "EXEC", "EXECUTE") and kind != u:
                    used.add(u)
                if kind == "WITH" and u in ("SELECT", "INSERT", "UPDATE", "DELETE", "MERGE") and \
                        self.kw(-1) != "(":
                    kind = u
                    until_semicolon = u == "MERGE"
            prev = t
            self.p += 1
        stmt = Stmt(kind, self.raw(a, self.p), line)
        if not self.eof() and self.tok().text == ";":
            self.p += 1
        return stmt

    def _continues(self, kind: str, word: str, prev: Token | None, used: set[str]) -> bool:
        pu = prev.upper if prev is not None and prev.kind == WORD else (prev.text if prev else "")
        if word == "SELECT" and pu in ("UNION", "ALL", "EXCEPT", "INTERSECT", "FOR", "AS"):
            return True
        if word == "WITH" and self.tok(1) is not None and self.tok(1).text == "(":
            return True  # table hint
        if kind == "INSERT" and word in ("SELECT", "WITH", "EXEC", "EXECUTE") and not (used & {"SELECT", "VALUES"}):
            return True
        if kind == "UPDATE" and word == "SET" and "SET" not in used:
            return True
        if kind == "DECLARE" and word == "SELECT" and pu == "FOR":
            return True
        if kind == "WITH" and word in ("SELECT", "INSERT", "UPDATE", "DELETE", "MERGE"):
            return True
        return False


# ---------------------------------------------------------------------- converter
@dataclass
class Param:
    name: str
    pg_name: str
    pg_type: str
    default: str | None
    output: bool


class TsqlConverter:
    def __init__(self, naming: Naming):
        self.naming = naming
        self.xl = Translator("tsql", naming)

    # ------------------------------------------------------------------ entry
    def convert(self, src: SourceObject) -> ConvertedObject:
        schema = src.schema or "dbo"
        obj = ConvertedObject(src.kind, schema, src.name, src.file, src.line, src.text,
                              self.naming.schema(schema), self.naming.ident(src.name).strip('"'))
        try:
            if src.kind == "procedure":
                obj.target_text = self._routine(src, obj, is_function=False)
            elif src.kind == "function":
                obj.target_text = self._routine(src, obj, is_function=True)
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

    # ------------------------------------------------------------------ headers
    def _split_header(self, src: SourceObject) -> tuple[list[Token], list[Token]]:
        """Return (header tokens after the object name, body tokens after AS)."""
        toks = tokenize(src.text)
        sig = [i for i, t in enumerate(toks) if not t.trivia]
        k = 0
        while k < len(sig) and toks[sig[k]].upper != "CREATE":
            k += 1
        k += 1
        if k < len(sig) and toks[sig[k]].upper == "OR":
            k += 2
        k += 1  # PROC / FUNCTION / TRIGGER / VIEW
        while k < len(sig) and (toks[sig[k]].kind in (WORD, QIDENT)) and k + 1 < len(sig) and \
                toks[sig[k + 1]].text == ".":
            k += 2
        k += 1  # object name
        depth = 0
        start = k
        while k < len(sig):
            t = toks[sig[k]]
            if t.text == "(":
                depth += 1
            elif t.text == ")":
                depth -= 1
            elif depth == 0 and t.upper == "AS" and src.kind != "function":
                break
            elif depth == 0 and t.upper == "AS" and src.kind == "function":
                # RETURNS <type> AS BEGIN  /  RETURNS TABLE AS RETURN
                break
            k += 1
        head = toks[sig[start]: sig[k]] if start < len(sig) and k > start else []
        body = toks[sig[k] + 1:] if k < len(sig) else []
        return head, body

    def _params(self, head: list[Token], obj: ConvertedObject) -> tuple[list[Param], str | None]:
        text = join(head).strip()
        returns = None
        m = re.search(r"\bRETURNS\b(.*)$", text, re.I | re.S)
        if m:
            returns = re.sub(r"\bWITH\b.*$", "", m.group(1), flags=re.I | re.S).strip()
            text = text[: m.start()]
        text = re.sub(r"\bWITH\s+(EXECUTE\s+AS\s+\S+|RECOMPILE|ENCRYPTION|SCHEMABINDING|NATIVE_COMPILATION)"
                      r"(\s*,\s*\w+)*\s*$", "", text.strip(), flags=re.I)
        text = text.strip()
        if text.startswith("(") and text.endswith(")"):
            text = text[1:-1]
        params = []
        for part in split_top(text):
            if not part:
                continue
            pm = re.match(r"(@\w+)\s+(?:AS\s+)?(.+?)(?:\s*=\s*(.+?))?\s*(\bOUT(?:PUT)?\b)?\s*(\bREADONLY\b)?\s*$",
                          part, re.I | re.S)
            if not pm:
                raise Todo("MC-PARSE", f"Could not parse parameter: {part}")
            pg_type, rules = map_type(pm.group(2), "tsql")
            for r in rules:
                obj.add(r, f"{pm.group(1)} {pm.group(2)} -> {pg_type}")
            default = pm.group(3)
            if default is not None:
                default = self._literal(default)
            params.append(Param(pm.group(1), Naming.param(pm.group(1)), pg_type, default, bool(pm.group(4))))
        return params, returns

    @staticmethod
    def _literal(v: str) -> str:
        v = v.strip()
        if v.upper() == "NULL":
            return "NULL"
        if v[:2].upper() == "N'":
            return v[1:]
        return v

    # ------------------------------------------------------------------ routines
    def _routine(self, src: SourceObject, obj: ConvertedObject, is_function: bool) -> str:
        head, body_toks = self._split_header(src)
        params, returns = self._params(head, obj)
        if is_function and returns and re.match(r"(@\w+\s+)?TABLE\b", returns, re.I):
            raise Todo("MC-UNSUPPORTED-SQL", "Table-valued function: rewrite as RETURNS TABLE (...) / SETOF")
        ctx = Ctx(obj=obj, is_function=is_function,
                  varmap={p.name.lower(): p.pg_name for p in params},
                  rowcount="@@ROWCOUNT" in src.text.upper())
        self.xl.string_vars = {p.pg_name for p in params if _is_text(p.pg_type)}
        if ctx.rowcount:
            ctx.declare.append("v_rowcount bigint;")
            obj.add("MC-ROWCOUNT", "@@ROWCOUNT uses GET DIAGNOSTICS after each statement")
        tree = Parser(body_toks).block()
        out = Out(depth=1)
        self._emit(tree, out, ctx)
        body = out.text() or f"{IND}NULL;"

        pdefs = []
        seen_default = False
        for p in params:
            mode = "INOUT " if p.output else ""
            default = p.default
            if p.output and default is None:
                default = "NULL"
            if default is not None:
                seen_default = True
            elif seen_default:
                default = "NULL"
                obj.add("MC-PARSE", f"{p.name} follows a parameter with a default: given DEFAULT NULL")
            pdefs.append(f"{mode}{p.pg_name} {p.pg_type}" + (f" DEFAULT {default}" if default is not None else ""))
        if ctx.return_code and not is_function:
            pdefs.append("INOUT p_return_code integer DEFAULT NULL")
            obj.add("MC-RETURN-CODE", "RETURN <n> became p_return_code")
        for i in range(ctx.result_sets):
            pdefs.append(f"INOUT p_result{'' if i == 0 else i + 1} refcursor DEFAULT NULL")
        if ctx.hoisted:
            obj.add("MC-HOISTED-DECLARE", f"{ctx.hoisted} declaration(s) moved to DECLARE")
        name = self.naming.qualified(obj.schema, obj.name)
        sig = ",\n    ".join(pdefs)
        sig = f"(\n    {sig}\n)" if pdefs else "()"
        if is_function:
            ret, rules = map_type(returns or "integer", "tsql")
            header = f"CREATE OR REPLACE FUNCTION {name}{sig}\nRETURNS {ret}\nLANGUAGE plpgsql"
        else:
            header = f"CREATE OR REPLACE PROCEDURE {name}{sig}\nLANGUAGE plpgsql"
        return dollar_body(header, ctx.declare, body)

    def _view(self, src: SourceObject, obj: ConvertedObject) -> str:
        _, body = self._split_header(src)
        sql = self.xl.statement(join(body).strip().rstrip(";"), obj, src.line, {})
        return f"CREATE OR REPLACE VIEW {self.naming.qualified(obj.schema, obj.name)} AS\n{sql};"

    def _trigger(self, src: SourceObject, obj: ConvertedObject) -> str:
        m = re.search(r"\bON\s+([\w\[\].\"]+)\s+(AFTER|FOR|INSTEAD\s+OF)\s+([\w\s,]+?)\s+AS\b", src.text,
                      re.I | re.S)
        if not m:
            raise Todo("MC-PARSE", "Could not parse trigger header")
        if m.group(2).upper().startswith("INSTEAD"):
            raise Todo("MC-UNSUPPORTED-SQL", "INSTEAD OF trigger: redesign (rule / view trigger)")
        parts = [unquote(p) for p in re.split(r"\.", m.group(1))]
        table = self.naming.qualified(*(parts if len(parts) == 2 else ["dbo", parts[0]]))
        events = [e.strip().upper() for e in m.group(3).split(",") if e.strip()]
        body_toks = tokenize(src.text[m.end():])
        ctx = Ctx(obj=obj, is_function=True, varmap={}, rowcount="@@ROWCOUNT" in src.text.upper())
        if ctx.rowcount:
            ctx.declare.append("v_rowcount bigint;")
        tree = Parser(body_toks).block()
        out = Out(depth=1)
        self._emit(tree, out, ctx)
        fn = f"{self.naming.qualified(obj.schema, obj.name)}_fn"
        body = out.text() + f"\n{IND}RETURN NULL;"
        func = dollar_body(f"CREATE OR REPLACE FUNCTION {fn}()\nRETURNS trigger\nLANGUAGE plpgsql",
                           ctx.declare, body)
        trig = []
        for ev in events:
            ref = {"INSERT": "REFERENCING NEW TABLE AS inserted",
                   "DELETE": "REFERENCING OLD TABLE AS deleted",
                   "UPDATE": "REFERENCING NEW TABLE AS inserted OLD TABLE AS deleted"}[ev]
            tname = obj.target_name if len(events) == 1 else f"{obj.target_name}_{ev.lower()}"
            trig.append(f"DROP TRIGGER IF EXISTS {tname} ON {table};\n"
                        f"CREATE TRIGGER {tname}\nAFTER {ev} ON {table}\n{ref}\n"
                        f"FOR EACH STATEMENT EXECUTE FUNCTION {fn}();")
        obj.add("MC-TRIGGER", "Statement-level trigger with transition tables (inserted / deleted), as in T-SQL")
        return func + "\n\n" + "\n\n".join(trig)

    # ------------------------------------------------------------------ statements
    def _emit(self, nodes: list, out: Out, ctx: Ctx) -> None:
        for n in nodes:
            if isinstance(n, Comment):
                out.add(n.text if n.text.startswith("--") else n.text)
            elif isinstance(n, Block):
                self._emit(n.body, out, ctx)
            elif isinstance(n, If):
                self._if(n, out, ctx)
            elif isinstance(n, While):
                self._while(n, out, ctx)
            elif isinstance(n, TryCatch):
                self._try(n, out, ctx)
            elif isinstance(n, Stmt):
                try:
                    self._stmt(n, out, ctx)
                except Todo as e:
                    ctx.obj.add(e.rule, str(e), n.line, n.text)
                    out.raw(todo_block(e.rule, str(e), n.text))

    def _cond(self, toks: list[Token], ctx: Ctx, line: int) -> str:
        text = join(toks).strip()
        text = re.sub(r"@@FETCH_STATUS\s*=\s*0", "FOUND", text, flags=re.I)
        text = re.sub(r"@@FETCH_STATUS\s*(<>|!=)\s*0", "NOT FOUND", text, flags=re.I)
        if text.upper() in ("FOUND", "NOT FOUND"):
            return text.upper()
        return self.xl.condition(text, ctx.obj, line, ctx.varmap)

    def _if(self, n: If, out: Out, ctx: Ctx) -> None:
        cond_text = join(n.cond).upper()
        # IF @@TRANCOUNT > 0 ROLLBACK inside a CATCH: the EXCEPTION block already rolled back
        if "@@TRANCOUNT" in cond_text and all(isinstance(s, Stmt) and s.kind in ("ROLLBACK", "COMMIT")
                                              for s in n.then) and n.other is None:
            out.add("-- (IF @@TRANCOUNT > 0 ROLLBACK removed: the EXCEPTION block rolls back its own changes)")
            ctx.obj.add("MC-TRY-CATCH", "IF @@TRANCOUNT > 0 ROLLBACK removed", n.line)
            return
        try:
            cond = self._cond(n.cond, ctx, n.line)
        except Todo as e:
            ctx.obj.add(e.rule, str(e), n.line, join(n.cond))
            out.raw(todo_block(e.rule, str(e), "IF " + join(n.cond)))
            return
        out.add(f"IF {cond} THEN")
        out.depth += 1
        self._emit(n.then, out, ctx)
        out.depth -= 1
        other = n.other
        while other and len([x for x in other if not isinstance(x, Comment)]) == 1 and \
                isinstance([x for x in other if not isinstance(x, Comment)][0], If):
            nxt = [x for x in other if not isinstance(x, Comment)][0]
            try:
                c2 = self._cond(nxt.cond, ctx, nxt.line)
            except Todo as e:
                ctx.obj.add(e.rule, str(e), nxt.line, join(nxt.cond))
                break
            out.add(f"ELSIF {c2} THEN")
            out.depth += 1
            self._emit(nxt.then, out, ctx)
            out.depth -= 1
            other = nxt.other
        if other:
            out.add("ELSE")
            out.depth += 1
            self._emit(other, out, ctx)
            out.depth -= 1
        out.add("END IF;")

    def _while(self, n: While, out: Out, ctx: Ctx) -> None:
        try:
            cond = self._cond(n.cond, ctx, n.line)
        except Todo as e:
            ctx.obj.add(e.rule, str(e), n.line, join(n.cond))
            out.raw(todo_block(e.rule, str(e), "WHILE " + join(n.cond)))
            return
        out.add(f"WHILE {cond} LOOP")
        out.depth += 1
        ctx.loops += 1
        self._emit(n.body, out, ctx)
        ctx.loops -= 1
        out.depth -= 1
        out.add("END LOOP;")

    def _try(self, n: TryCatch, out: Out, ctx: Ctx) -> None:
        ctx.obj.add("MC-TRY-CATCH", "TRY/CATCH became BEGIN ... EXCEPTION WHEN OTHERS", n.line)
        out.add("BEGIN")
        out.depth += 1
        ctx.in_try += 1
        self._emit(n.body, out, ctx)
        ctx.in_try -= 1
        out.depth -= 1
        out.add("EXCEPTION WHEN OTHERS THEN")
        out.depth += 1
        ctx.in_catch += 1
        self._emit(n.handler, out, ctx)
        ctx.in_catch -= 1
        out.depth -= 1
        out.add("END;")

    def _stmt(self, s: Stmt, out: Out, ctx: Ctx) -> None:
        obj, k, text = ctx.obj, s.kind, s.text
        up = text.upper()
        text = re.sub(r"\bERROR_MESSAGE\s*\(\s*\)", "SQLERRM", text, flags=re.I)
        text = re.sub(r"\bERROR_NUMBER\s*\(\s*\)", "SQLSTATE", text, flags=re.I)
        text = re.sub(r"\bERROR_(LINE|SEVERITY|STATE|PROCEDURE)\s*\(\s*\)", "NULL", text, flags=re.I)

        if k == "DECLARE":
            return self._declare(s, text, out, ctx)
        if k == "SET":
            return self._set(s, text, out, ctx)
        if k == "SELECT":
            return self._select(s, text, out, ctx)
        if k in ("INSERT", "UPDATE", "DELETE", "MERGE", "WITH", "TRUNCATE"):
            if k == "INSERT" and re.search(r"\bEXEC(UTE)?\b", up):
                raise Todo("MC-UNSUPPORTED-SQL", "INSERT ... EXEC: call the routine and insert its result")
            sql = self.xl.statement(text, obj, s.line, ctx.varmap)
            out.add(end(sql))
            if ctx.rowcount:
                out.add("GET DIAGNOSTICS v_rowcount = ROW_COUNT;")
            return
        if k in ("EXEC", "EXECUTE"):
            return self._exec(s, text, out, ctx)
        if k == "RETURN":
            expr = text[6:].strip()
            if ctx.is_function:
                out.add(f"RETURN {self.xl.expression(expr, obj, s.line, ctx.varmap)};" if expr else "RETURN NULL;")
            elif expr:
                ctx.return_code = True
                out.add(f"p_return_code := {self.xl.expression(expr, obj, s.line, ctx.varmap)};")
                out.add("RETURN;")
            else:
                out.add("RETURN;")
            return
        if k == "PRINT":
            obj.add("MC-OUTPUT", "PRINT became RAISE NOTICE", s.line)
            out.add(f"RAISE NOTICE '%', {self.xl.expression(text[5:].strip(), obj, s.line, ctx.varmap)};")
            return
        if k == "RAISERROR":
            return self._raiserror(s, text, out, ctx)
        if k == "THROW":
            obj.add("MC-RAISE", "THROW became RAISE", s.line)
            args = text[5:].strip()
            if not args:
                out.add("RAISE;")
                return
            parts = split_top(args)
            if len(parts) < 2:
                raise Todo("MC-PARSE", "THROW needs number, message, state")
            msg = self.xl.expression(parts[1], obj, s.line, ctx.varmap)
            num = parts[0].strip()
            out.add(f"RAISE EXCEPTION USING ERRCODE = 'P0001', MESSAGE = {msg}, DETAIL = 'error {num}';")
            return
        if k == "BEGIN":  # BEGIN TRAN
            obj.add("MC-TXN-CONTROL", "BEGIN TRANSACTION removed: PL/pgSQL runs inside the caller's transaction",
                    s.line)
            out.add(f"-- {text} (removed: transactions start implicitly)")
            return
        if k in ("COMMIT", "ROLLBACK"):
            word = "COMMIT" if k == "COMMIT" else "ROLLBACK"
            if ctx.in_catch and k == "ROLLBACK":
                obj.add("MC-TRY-CATCH", "ROLLBACK in CATCH removed: the EXCEPTION block already rolled back",
                        s.line)
                out.add(f"-- {text} (removed: the EXCEPTION block rolled back the block's changes)")
                return
            if ctx.in_try or ctx.in_catch:
                obj.add("MC-TXN-CONTROL", f"{word} inside TRY removed: the block commits with the caller", s.line)
                out.add(f"-- {text} (removed: no {word} inside a block with an EXCEPTION handler)")
                return
            if ctx.is_function:
                raise Todo("MC-FUNC-TXN", f"{word} inside a function")
            obj.add("MC-TXN-CONTROL", f"{word}: call this procedure outside an explicit transaction", s.line)
            if re.search(r"\b(TRAN|TRANSACTION)\s+\w+", text, re.I) or re.search(r"\bSAVE\b", up):
                raise Todo("MC-TXN-CONTROL", "Named / save-point transactions need manual review")
            out.add(f"{word};")
            return
        if k == "OPEN":
            out.add(end(f"OPEN {self._cursor(text[4:])}"))
            return
        if k == "FETCH":
            m = re.match(r"FETCH\s+(?:NEXT\s+)?(?:FROM\s+)?(\w+)\s+INTO\s+(.+)$", text, re.I | re.S)
            if not m:
                raise Todo("MC-CURSOR", "FETCH form not supported")
            targets = [ctx.varmap.get(v.strip().lower(), Naming.local(v.strip())) for v in split_top(m.group(2))]
            out.add(f"FETCH {self._cursor(m.group(1))} INTO {', '.join(targets)};")
            return
        if k == "CLOSE":
            out.add(end(f"CLOSE {self._cursor(text[5:])}"))
            return
        if k == "DEALLOCATE":
            out.add(f"-- {text} (not needed)")
            return
        if k == "BREAK":
            out.add("EXIT;")
            return
        if k == "CONTINUE":
            out.add("CONTINUE;")
            return
        if k == "CREATE":
            m = re.match(r"CREATE\s+TABLE\s+(#\w+)\s*(\(.*\))\s*$", text, re.I | re.S)
            if not m:
                raise Todo("MC-UNSUPPORTED-SQL", "DDL inside a routine")
            obj.add("MC-TEMP-TABLE", f"{m.group(1)} became a TEMP table", s.line)
            sql = self.xl.statement(f"CREATE TABLE {m.group(1)} {m.group(2)}", obj, s.line, ctx.varmap)
            sql = re.sub(r"^CREATE TABLE", "CREATE TEMP TABLE", sql)
            out.add(f"{sql} ON COMMIT DROP;")
            return
        if k == "DROP":
            m = re.match(r"DROP\s+TABLE\s+(?:IF\s+EXISTS\s+)?(#\w+)\s*$", text, re.I)
            if not m:
                raise Todo("MC-UNSUPPORTED-SQL", "DDL inside a routine")
            out.add(f"DROP TABLE IF EXISTS {self.naming.ident(m.group(1))};")
            return
        if k == "GOTO":
            raise Todo("MC-GOTO", "GOTO")
        raise Todo("MC-UNSUPPORTED-SQL", f"{k} statement")

    def _cursor(self, name: str) -> str:
        return self.naming.ident(name.strip().rstrip(";").strip())

    def _declare(self, s: Stmt, text: str, out: Out, ctx: Ctx) -> None:
        body = text[7:].strip()
        m = re.match(r"(\w+)\s+CURSOR\b(.*?)\bFOR\b(.*)$", body, re.I | re.S)
        if m and not body.startswith("@"):
            ctx.obj.add("MC-CURSOR", f"Cursor {m.group(1)}", s.line)
            sel = re.sub(r"\bFOR\s+(READ\s+ONLY|UPDATE(\s+OF\s+.*)?)\s*$", "", m.group(3), flags=re.I | re.S)
            sql = self.xl.statement(sel.strip(), ctx.obj, s.line, ctx.varmap)
            ctx.declare.append(f"{self._cursor(m.group(1))} CURSOR FOR {sql};")
            ctx.hoisted += 1
            return
        for part in split_top(body):
            pm = re.match(r"(@\w+)\s+(?:AS\s+)?(.+?)(?:\s*=\s*(.+))?$", part, re.I | re.S)
            if not pm:
                raise Todo("MC-PARSE", f"DECLARE {part}")
            name = Naming.local(pm.group(1))
            ctx.varmap[pm.group(1).lower()] = name
            tdef = pm.group(2).strip()
            if re.match(r"TABLE\s*\(", tdef, re.I):
                ctx.obj.add("MC-TABLE-VARIABLE", f"{pm.group(1)} became TEMP table {name}", s.line)
                sql = self.xl.statement(f"CREATE TABLE {name} {tdef[5:].strip()}", ctx.obj, s.line, ctx.varmap)
                out.add(re.sub(r"^CREATE TABLE", "CREATE TEMP TABLE", sql) + " ON COMMIT DROP;")
                continue
            pg_type, rules = map_type(tdef, "tsql")
            for r in rules:
                ctx.obj.add(r, f"{pm.group(1)} {tdef} -> {pg_type}", s.line)
            ctx.declare.append(f"{name} {pg_type};")
            ctx.hoisted += 1
            if _is_text(pg_type):
                self.xl.string_vars.add(name)
            if pm.group(3):
                out.add(f"{name} := {self.xl.expression(pm.group(3), ctx.obj, s.line, ctx.varmap)};")

    def _set(self, s: Stmt, text: str, out: Out, ctx: Ctx) -> None:
        body = text[3:].strip()
        if re.match(r"(NOCOUNT|XACT_ABORT|ANSI_\w+|QUOTED_IDENTIFIER|ARITHABORT|CONCAT_NULL_YIELDS_NULL|"
                    r"DATEFIRST|DATEFORMAT|LOCK_TIMEOUT|DEADLOCK_PRIORITY|ROWCOUNT)\b", body, re.I):
            ctx.obj.add("MC-SESSION-SET", f"SET {body.split()[0]} removed", s.line)
            out.add(f"-- SET {body} (removed)")
            return
        if re.match(r"TRANSACTION\s+ISOLATION\s+LEVEL", body, re.I):
            if "UNCOMMITTED" in body.upper():
                ctx.obj.add("MC-NOLOCK", "READ UNCOMMITTED isolation", s.line, text)
            else:
                ctx.obj.add("MC-TXN-CONTROL", "Isolation level set inside routine", s.line, text)
            out.add(f"-- SET {body} (set the isolation level on the calling transaction instead)")
            return
        m = re.match(r"(@\w+)\s*([+\-*/%|&^]?=)\s*(.+)$", body, re.S)
        if not m:
            raise Todo("MC-PARSE", f"SET {body}")
        name = ctx.varmap.get(m.group(1).lower(), Naming.local(m.group(1)))
        if re.match(r"\s*N?'\s*(SELECT|WITH)\b", m.group(3), re.I):
            ctx.select_vars.add(name)
        if re.search(r"N?'[^']*\b(SELECT|INSERT|UPDATE|DELETE|FROM|WHERE|ORDER\s+BY)\b[^']*'", m.group(3), re.I):
            ctx.obj.add("MC-DYNAMIC-SQL-TEXT", f"{m.group(1)} builds SQL text that is not converted", s.line,
                        text, "Rewrite with format('... %I ... %L', ...) using target names")
        op = m.group(2)
        expr = m.group(3)
        if op != "=":
            expr = f"{m.group(1)} {op[0]} ({expr})"
        out.add(f"{name} := {self.xl.expression(expr, ctx.obj, s.line, ctx.varmap)};")

    def _select(self, s: Stmt, text: str, out: Out, ctx: Ctx) -> None:
        obj = ctx.obj
        toks = [t for t in tokenize(text)]
        sig = [t for t in toks if not t.trivia]
        # SELECT ... INTO #temp FROM ...
        m = re.search(r"\bINTO\s+(#\w+)", text, re.I)
        if m:
            obj.add("MC-TEMP-TABLE", f"SELECT INTO {m.group(1)} became CREATE TEMP TABLE AS", s.line)
            sql = self.xl.statement(text[: m.start()] + text[m.end():], obj, s.line, ctx.varmap)
            out.add(f"CREATE TEMP TABLE {self.naming.ident(m.group(1))} ON COMMIT DROP AS {end(sql)}")
            return
        # SELECT @a = expr, @b = expr [FROM ...]
        if len(sig) > 2 and sig[1].kind == VAR and sig[2].text == "=":
            return self._select_assign(s, text, out, ctx)
        # bare SELECT = result set
        if ctx.is_function:
            raise Todo("MC-UNSUPPORTED-SQL", "Result-set SELECT inside a function")
        sql = self._locks(text, self.xl.statement(text, obj, s.line, ctx.varmap), obj, s.line)
        ctx.result_sets += 1
        cur = "p_result" if ctx.result_sets == 1 else f"p_result{ctx.result_sets}"
        obj.add("MC-RESULTSET-REFCURSOR", f"Result set returned through {cur}", s.line)
        out.add(f"OPEN {cur} FOR {end(sql)}")

    def _select_assign(self, s: Stmt, text: str, out: Out, ctx: Ctx) -> None:
        obj = ctx.obj
        body = text[6:].strip()
        fm = _top_level_from(body)
        select_list, rest = (body[:fm], body[fm:]) if fm is not None else (body, "")
        targets, exprs = [], []
        for item in split_top(select_list):
            im = re.match(r"(@\w+)\s*=\s*(.+)$", item, re.S)
            if not im:
                raise Todo("MC-PARSE", "SELECT mixes assignments and result columns")
            targets.append(ctx.varmap.get(im.group(1).lower(), Naming.local(im.group(1))))
            exprs.append(im.group(2))
        obj.add("MC-SELECT-ASSIGN", "SELECT @v = col became SELECT col INTO v (sets NULL when no row matches)",
                s.line)
        if not rest:
            for t, e in zip(targets, exprs, strict=False):
                out.add(f"{t} := {self.xl.expression(e, obj, s.line, ctx.varmap)};")
            return
        sql = self.xl.statement(f"SELECT {', '.join(exprs)} {rest}", obj, s.line, ctx.varmap)
        sql = self._locks(text, sql, obj, s.line)
        out.add(end(insert_into(sql, targets)))
        if ctx.rowcount:
            out.add("GET DIAGNOSTICS v_rowcount = ROW_COUNT;")

    @staticmethod
    def _locks(text: str, sql: str, obj: ConvertedObject, line: int) -> str:
        hints = re.findall(r"\b(UPDLOCK|HOLDLOCK|XLOCK|SERIALIZABLE|TABLOCKX?|PAGLOCK|READPAST)\b", text, re.I)
        if not hints:
            return sql
        if {h.upper() for h in hints} & {"UPDLOCK", "HOLDLOCK", "XLOCK", "SERIALIZABLE"}:
            obj.add("MC-LOCK-HINT", f"{', '.join(sorted({h.upper() for h in hints}))} became FOR UPDATE", line, text)
            return f"{sql} FOR UPDATE"
        obj.add("MC-LOCK-HINT", f"Lock hints dropped: {', '.join(hints)}", line, text)
        return sql

    def _exec(self, s: Stmt, text: str, out: Out, ctx: Ctx) -> None:
        obj = ctx.obj
        body = re.sub(r"^EXEC(UTE)?\s*", "", text, flags=re.I).strip()
        if body.startswith("("):
            obj.add("MC-DYNAMIC-SQL", "EXEC(@sql) became EXECUTE", s.line, text)
            expr = self.xl.expression(body[1:-1] if body.endswith(")") else body[1:], obj, s.line, ctx.varmap)
            if expr in ctx.select_vars and not ctx.is_function:
                ctx.result_sets += 1
                cur = "p_result" if ctx.result_sets == 1 else f"p_result{ctx.result_sets}"
                obj.add("MC-RESULTSET-REFCURSOR", f"Dynamic result set returned through {cur}", s.line)
                out.add(f"OPEN {cur} FOR EXECUTE {expr};")
            else:
                out.add(f"EXECUTE {expr};")
            return
        m = re.match(r"(?:(@\w+)\s*=\s*)?([\w\[\].\"]+)\s*(.*)$", body, re.S)
        if not m:
            raise Todo("MC-PARSE", "EXEC form not recognised")
        proc = m.group(2)
        if proc.lower().endswith("sp_executesql"):
            args = split_top(m.group(3))
            obj.add("MC-DYNAMIC-SQL", "sp_executesql", s.line, text)
            if len(args) > 1:
                raise Todo("MC-DYNAMIC-SQL", "sp_executesql with parameters: rewrite with EXECUTE ... USING $1")
            out.add(f"EXECUTE {self.xl.expression(args[0], obj, s.line, ctx.varmap)};")
            return
        if proc.lower().startswith(("xp_", "sp_")) or ".sys." in proc.lower():
            raise Todo("MC-UNSUPPORTED-SQL", f"System procedure {proc}")
        parts = [unquote(p) for p in proc.split(".")]
        name = self.naming.qualified(*(parts[-2:] if len(parts) >= 2 else ["dbo", parts[0]]))
        args = []
        for a in split_top(m.group(3)) if m.group(3).strip() else []:
            a = re.sub(r"\s+OUT(PUT)?\s*$", "", a, flags=re.I)
            am = re.match(r"(@\w+)\s*=\s*(.+)$", a, re.S)
            if am:
                args.append(f"{Naming.param(am.group(1))} => {self._arg(am.group(2), ctx, s.line)}")
            else:
                args.append(self._arg(a, ctx, s.line))
        if m.group(1):
            args.append(f"p_return_code => {ctx.varmap.get(m.group(1).lower(), Naming.local(m.group(1)))}")
        out.add(f"CALL {name}({', '.join(args)});")

    def _arg(self, a: str, ctx: Ctx, line: int) -> str:
        a = a.strip()
        if re.fullmatch(r"@\w+", a):
            return ctx.varmap.get(a.lower(), Naming.local(a))
        return self.xl.expression(a, ctx.obj, line, ctx.varmap)

    def _raiserror(self, s: Stmt, text: str, out: Out, ctx: Ctx) -> None:
        obj = ctx.obj
        obj.add("MC-RAISE", "RAISERROR became RAISE (RAISERROR >= 11 continues in T-SQL; RAISE EXCEPTION stops)",
                s.line)
        inner = text[text.index("(") + 1: text.rindex(")")] if "(" in text else ""
        parts = split_top(inner)
        if len(parts) < 3:
            raise Todo("MC-PARSE", "RAISERROR needs message, severity, state")
        msg, sev = parts[0], parts[1].strip()
        args = parts[3:]
        level = "EXCEPTION" if not sev.isdigit() or int(sev) > 10 else "NOTICE"
        if msg.lstrip().upper().startswith(("'", "N'")):
            lit = self._literal(msg)
            lit = re.sub(r"%[-+ #0]*\d*(?:\.\d+)?[dsiuxXo]", "%", lit)
            vals = [self._arg(a, ctx, s.line) for a in args]
            out.add(f"RAISE {level} {lit}{''.join(', ' + v for v in vals)};")
        else:
            out.add(f"RAISE {level} '%', {self._arg(msg, ctx, s.line)};")


@dataclass
class Ctx:
    obj: ConvertedObject
    is_function: bool
    varmap: dict[str, str]
    rowcount: bool = False
    declare: list[str] = field(default_factory=list)
    hoisted: int = 0
    result_sets: int = 0
    return_code: bool = False
    select_vars: set[str] = field(default_factory=set)
    in_try: int = 0
    in_catch: int = 0
    loops: int = 0


def _is_text(pg_type: str) -> bool:
    return pg_type.lower().startswith(("varchar", "char", "text"))


def _top_level_from(body: str) -> int | None:
    depth, q = 0, None
    up = body.upper()
    for i, ch in enumerate(body):
        if q:
            if ch == q:
                q = None
            continue
        if ch == "'":
            q = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif depth == 0 and up.startswith("FROM", i) and (i == 0 or not up[i - 1].isalnum() and up[i - 1] != "_") \
                and (i + 4 >= len(up) or not (up[i + 4].isalnum() or up[i + 4] == "_")):
            return i
    return None


_ = STRING  # re-exported token kinds keep the import list honest
