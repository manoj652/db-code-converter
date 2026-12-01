"""Action items raised while converting or assessing code, and the rule catalogue behind them."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

# id: (severity, effort minutes for a developer, banking-risk?, meaning)
# severity: error = will not work / changes results; warning = review required; info = converted, note the difference
RULES: dict[str, tuple[str, int, bool, str]] = {
    # ---- structure
    "MC-PARSE": ("error", 60, False, "Statement could not be parsed; kept as a commented TODO"),
    "MC-UNSUPPORTED-SQL": ("error", 30, False, "SQL construct the converter does not translate; kept as TODO"),
    "MC-SQLGLOT-WARN": ("warning", 15, False, "Translator reported an approximation for this statement"),
    "MC-RESULTSET-REFCURSOR": ("info", 10, False, "Procedure returns a result set: now an INOUT refcursor parameter"),
    "MC-RETURN-CODE": ("info", 5, False, "Procedure return code moved to an INOUT p_return_code parameter"),
    "MC-HOISTED-DECLARE": ("info", 0, False, "Variable declarations moved to the DECLARE section"),
    "MC-TEMP-TABLE": ("info", 10, False, "#temp table became a TEMP table (ON COMMIT DROP)"),
    "MC-TABLE-VARIABLE": ("warning", 30, False, "Table variable needs a TEMP table or array"),
    "MC-CURSOR": ("info", 15, False, "Cursor converted; consider a set-based rewrite"),
    "MC-GOTO": ("error", 60, False, "GOTO / labels have no PL/pgSQL equivalent"),
    "MC-UPDATE-FROM-ALIAS": ("error", 30, False, "UPDATE alias ... FROM: rewrite as UPDATE table SET ... FROM other WHERE ..."),
    "MC-DELETE-TOP": ("error", 20, False, "DELETE TOP (n): rewrite with ctid / key subquery and LIMIT"),
    "MC-SELECT-ASSIGN": ("info", 5, False, "SELECT @v = col became SELECT col INTO v"),
    "MC-SELECT-INTO-STRICT": ("info", 0, True, "SELECT INTO STRICT keeps Oracle's NO_DATA_FOUND / TOO_MANY_ROWS behaviour"),
    "MC-PACKAGE": ("warning", 60, False, "Oracle package split into a schema of routines"),
    "MC-PACKAGE-STATE": ("warning", 60, True, "Package variables (session state) emulated with set_config/current_setting: review types and reset points"),
    "MC-BULK": ("warning", 45, False, "BULK COLLECT / FORALL: rewrite set-based or with arrays"),
    "MC-TRIGGER": ("info", 15, False, "Trigger split into a trigger function and CREATE TRIGGER"),
    "MC-CONNECT-BY": ("error", 90, False, "Hierarchical CONNECT BY query: rewrite as WITH RECURSIVE"),
    "MC-ROWNUM": ("error", 20, False, "ROWNUM: use LIMIT / row_number()"),
    "MC-OUTER-JOIN-PLUS": ("error", 30, True, "Oracle (+) outer join: rewrite as LEFT/RIGHT JOIN (silently becomes INNER if dropped)"),
    "MC-SEQUENCE": ("info", 0, False, "seq.NEXTVAL became nextval('seq')"),
    "MC-IDENTITY-FETCH": ("warning", 20, True, "SCOPE_IDENTITY()/@@IDENTITY became lastval(); prefer INSERT ... RETURNING"),
    "MC-ROWCOUNT": ("info", 5, False, "@@ROWCOUNT / SQL%ROWCOUNT became GET DIAGNOSTICS ... ROW_COUNT"),
    "MC-ERROR-VAR": ("error", 45, True, "@@ERROR checks: rewrite with an EXCEPTION block"),
    "MC-OUTPUT": ("info", 0, False, "PRINT / DBMS_OUTPUT became RAISE NOTICE"),
    "MC-RAISE": ("info", 5, False, "RAISERROR / THROW / RAISE_APPLICATION_ERROR became RAISE EXCEPTION"),
    "MC-FORMAT": ("error", 15, False, "FORMAT() with .NET format strings: use to_char()"),
    "MC-SESSION-SET": ("info", 0, False, "SET NOCOUNT / XACT_ABORT / ANSI options removed (no PostgreSQL equivalent needed)"),
    # ---- transactions & error handling (banking)
    "MC-TRY-CATCH": ("warning", 20, True, "TRY/CATCH became EXCEPTION: the block's changes roll back to the block start"),
    "MC-TXN-IN-HANDLER": ("error", 60, True, "COMMIT/ROLLBACK inside an error handler is not allowed in PL/pgSQL"),
    "MC-TXN-CONTROL": ("warning", 30, True, "Explicit transaction control: allowed only in procedures called outside a transaction"),
    "MC-TRANCOUNT": ("error", 30, True, "@@TRANCOUNT / XACT_STATE() have no PL/pgSQL equivalent"),
    "MC-AUTONOMOUS": ("error", 180, True, "PRAGMA AUTONOMOUS_TRANSACTION (often audit logging): needs dblink / pg_background / app-side logging"),
    "MC-FUNC-TXN": ("error", 30, True, "COMMIT/ROLLBACK inside a function is not allowed in PostgreSQL"),
    # ---- banking risk patterns
    "MC-MONEY-FLOAT": ("error", 30, True, "Monetary value cast to or stored as float / real"),
    "MC-MONEY-TYPE": ("info", 0, True, "money / smallmoney mapped to numeric(19,4)"),
    "MC-INT-DIVISION": ("info", 0, True, "Oracle division is decimal: left operand cast to NUMERIC so integer operands do not truncate"),
    "MC-ADD-MONTHS": ("warning", 15, True, "ADD_MONTHS became interval arithmetic: month-end dates differ (EMI / due-date schedules)"),
    "MC-ROUNDING": ("warning", 15, True, "ROUND/TRUNC on amounts: confirm the rounding mode (banker's vs half-up) matches"),
    "MC-NOW-TZ": ("warning", 10, True, "GETDATE()/SYSDATE is server-local time; cloud servers run in UTC: check business-date and cut-off logic"),
    "MC-LOCK-HINT": ("warning", 15, True, "UPDLOCK/HOLDLOCK became SELECT ... FOR UPDATE; other lock hints dropped: review concurrency"),
    "MC-NOLOCK": ("warning", 15, True, "NOLOCK / READ UNCOMMITTED dirty reads in source: PostgreSQL never dirty-reads; results may differ"),
    "MC-DYNAMIC-SQL-TEXT": ("error", 45, True, "SQL assembled from string fragments still uses source names and syntax: rewrite with format()"),
    "MC-DYNAMIC-SQL": ("warning", 45, True, "Dynamic SQL: review for injection and use format(%I/%L) / USING parameters"),
    "MC-EMPTY-STRING": ("warning", 15, True, "Oracle treats '' as NULL; PostgreSQL does not: check NULL / '' comparisons"),
    "MC-NULL-CONCAT": ("info", 5, True, "String concatenation with NULL: CONCAT() vs || semantics differ"),
    "MC-DATEDIFF": ("warning", 15, True, "DATEDIFF counts boundaries crossed; converted arithmetic may differ by one (day-count conventions)"),
    "MC-LEN-TRIM": ("info", 5, False, "LEN ignores trailing spaces; LENGTH does not"),
    "MC-TRY-CONVERT": ("error", 20, False, "TRY_CAST / TRY_CONVERT: PostgreSQL CAST raises instead of returning NULL"),
    # ---- cloud compatibility (same-engine moves)
    "MC-CLOUD-UNSUPPORTED": ("error", 120, False, "Feature not available on the chosen managed service"),
    "MC-CLOUD-LIMITED": ("warning", 45, False, "Feature works differently / is limited on the chosen managed service"),
    # ---- application code
    "MC-APP-SQL": ("warning", 20, False, "Embedded SQL uses source-dialect syntax; converted suggestion provided"),
    "MC-APP-SQL-OK": ("info", 0, False, "Embedded SQL is portable"),
}

SEVERITY_RANK = {"error": 3, "warning": 2, "info": 1}


@dataclass
class Issue:
    rule: str
    object: str  # schema.name of the database object or app file path
    message: str
    line: int | None = None
    snippet: str | None = None
    suggestion: str | None = None

    @property
    def severity(self) -> str:
        return RULES.get(self.rule, ("warning", 15, False, ""))[0]

    @property
    def effort_minutes(self) -> int:
        return RULES.get(self.rule, ("warning", 15, False, ""))[1]

    @property
    def banking_risk(self) -> bool:
        return RULES.get(self.rule, ("warning", 15, False, ""))[2]

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d.update(severity=self.severity, effort_minutes=self.effort_minutes, banking_risk=self.banking_risk)
        return d


@dataclass
class ConvertedObject:
    kind: str  # procedure | function | trigger | view | package
    schema: str
    name: str
    source_file: str
    source_line: int
    source_text: str
    target_schema: str = ""
    target_name: str = ""
    target_text: str = ""
    issues: list[Issue] = field(default_factory=list)
    dialect: str = ""  # tsql | oracle (source)
    compiled: bool | None = None  # set by `migconv compile-check`
    compile_error: str | None = None

    @property
    def fqn(self) -> str:
        return f"{self.schema}.{self.name}" if self.schema else self.name

    @property
    def target_fqn(self) -> str:
        return f"{self.target_schema}.{self.target_name}" if self.target_schema else self.target_name

    @property
    def todo_count(self) -> int:
        """Fail-closed TODO blocks plus error-level issues."""
        blocks = self.target_text.count("MIGCONV-TODO [") // 2  # comment line + RAISE line per block
        return max(blocks, sum(1 for i in self.issues if i.severity == "error"))

    @property
    def status(self) -> str:
        if self.todo_count:
            return "needs manual work"
        if self.compiled is False:
            return "does not compile"
        if any(i.severity == "warning" for i in self.issues):
            return "converted, review"
        return "converted"

    @property
    def effort_minutes(self) -> int:
        return 10 + sum(i.effort_minutes for i in self.issues)  # 10 min baseline review per object

    def add(self, rule: str, message: str, line: int | None = None, snippet: str | None = None,
            suggestion: str | None = None) -> None:
        key = (rule, message, line)
        if any((i.rule, i.message, i.line) == key for i in self.issues):
            return
        self.issues.append(Issue(rule, self.fqn, message, line, (snippet or "")[:300] or None, suggestion))

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind, "dialect": self.dialect, "source": self.fqn, "target": self.target_fqn, "file": self.source_file,
            "line": self.source_line, "status": self.status, "effort_minutes": self.effort_minutes,
            "compiled": self.compiled, "compile_error": self.compile_error,
            "issues": [i.to_dict() for i in self.issues],
        }
