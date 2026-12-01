import pytest

from migconv.issues import ConvertedObject
from migconv.naming import Naming
from migconv.sqlxlate import Todo, Translator, todo_block

N = Naming({"dbo": "core", "LOANS": "loans"}, snake_case=True)


def obj():
    return ConvertedObject("procedure", "dbo", "x", "f.sql", 1, "")


def t(sql, dialect="tsql", varmap=None):
    o = obj()
    return Translator(dialect, N).statement(sql, o, 1, varmap or {}), {i.rule for i in o.issues}


@pytest.mark.parametrize(("sql", "expected"), [
    ("SELECT TOP 5 a FROM dbo.T ORDER BY a", "SELECT a FROM core.t ORDER BY a NULLS FIRST LIMIT 5"),
    ("SELECT ISNULL(Balance, 0) FROM dbo.Accounts", "SELECT COALESCE(balance, 0) FROM core.accounts"),
    ("INSERT INTO dbo.Transactions (AccountId, Amount) VALUES (1, 2)",
     "INSERT INTO core.transactions (account_id, amount) VALUES (1, 2)"),
    ("SELECT IIF(a > 0, 'P', 'N') FROM dbo.T", "SELECT CASE WHEN a > 0 THEN 'P' ELSE 'N' END FROM core.t"),
    ("SELECT NEWID()", "SELECT GEN_RANDOM_UUID()"),
    ("SELECT 'a' + CAST(1 AS varchar(5))", "SELECT 'a' || CAST(1 AS VARCHAR(5))"),
    ("SELECT N'abc'", "SELECT 'abc'"),
    ("SELECT CAST(x AS money)", "SELECT CAST(x AS DECIMAL(19, 4))"),
    ("SELECT dbo.fn_AvailableBalance(1)", "SELECT core.fn_available_balance(1)"),
])
def test_tsql_statements(sql, expected):
    assert t(sql)[0] == expected


@pytest.mark.parametrize(("sql", "expected"), [
    ("SELECT NVL(a, 0) FROM dual", "SELECT COALESCE(a, 0) FROM dual"),
    ("SELECT a FROM LOANS.loan_accounts WHERE ROWNUM <= 10", "SELECT a FROM loans.loan_accounts LIMIT 10"),
    ("SELECT a FROM t WHERE b = 1 AND ROWNUM < 4", "SELECT a FROM t WHERE b = 1 LIMIT 3"),
    ("SELECT DECODE(s, 'A', 1, 0) FROM dual", "SELECT CASE WHEN s = 'A' THEN 1 ELSE 0 END FROM dual"),
    ("SELECT accrual_seq.NEXTVAL FROM dual", "SELECT NEXTVAL('accrual_seq') FROM dual"),
    ("SELECT LOANS.accrual_seq.NEXTVAL FROM dual", "SELECT NEXTVAL('loans.accrual_seq') FROM dual"),
    ("SELECT TO_NUMBER(s) FROM dual", "SELECT CAST(s AS DECIMAL) FROM dual"),
    ("SELECT TRUNC(v_due_date) FROM dual", "SELECT DATE_TRUNC('DAY', v_due_date) FROM dual"),
    ("SELECT TRUNC(v_amount, 2) FROM dual", "SELECT TRUNC(v_amount, 2) FROM dual"),
    ("SELECT v_amt / 12 FROM dual", "SELECT CAST(v_amt AS DECIMAL) / 12 FROM dual"),
])
def test_oracle_statements(sql, expected):
    assert t(sql, "oracle")[0] == expected


def test_oracle_division_never_becomes_float():
    out, _ = t("SELECT ROUND(p_principal * v_r / (POWER(1 + v_r, n) - 1), 2) FROM dual", "oracle")
    assert "DOUBLE" not in out.upper() and "CAST(p_principal * v_r AS DECIMAL)" in out


def test_add_months_is_flagged():
    out, rules = t("SELECT ADD_MONTHS(d, 1) FROM dual", "oracle")
    assert "INTERVAL '1 MONTH'" in out and "MC-ADD-MONTHS" in rules


@pytest.mark.parametrize(("sql", "dialect", "rule"), [
    ("SELECT a FROM x, y WHERE x.id = y.id(+)", "oracle", "MC-OUTER-JOIN-PLUS"),
    ("SELECT id FROM t START WITH p IS NULL CONNECT BY PRIOR id = p", "oracle", "MC-CONNECT-BY"),
    ("SELECT a FROM t WHERE ROWNUM <= 5 ORDER BY a", "oracle", "MC-ROWNUM"),
    ("SELECT a FROM t WHERE ROWNUM <= 5 OR b = 1", "oracle", "MC-ROWNUM"),
    ("SELECT MONTHS_BETWEEN(a, b) FROM dual", "oracle", "MC-UNSUPPORTED-SQL"),
    ("SELECT DBMS_RANDOM.VALUE FROM dual", "oracle", "MC-UNSUPPORTED-SQL"),
    ("DELETE TOP (10) FROM dbo.Log", "tsql", "MC-DELETE-TOP"),
    ("SELECT FORMAT(x, 'N2')", "tsql", "MC-FORMAT"),
    ("IF @@ERROR <> 0 RETURN", "tsql", "MC-ERROR-VAR"),
    ("SELECT @@TRANCOUNT", "tsql", "MC-TRANCOUNT"),
    ("UPDATE a SET a.x = 1 FROM dbo.T a JOIN dbo.U u ON u.id = a.id", "tsql", "MC-UPDATE-FROM-ALIAS"),
    ("SELECT FROM WHERE", "tsql", "MC-PARSE"),
])
def test_refused_constructs(sql, dialect, rule):
    with pytest.raises(Todo) as e:
        t(sql, dialect)
    assert e.value.rule == rule


@pytest.mark.parametrize(("sql", "rule"), [
    ("SELECT a FROM dbo.T WITH (NOLOCK)", "MC-NOLOCK"),
    ("SELECT GETDATE()", "MC-NOW-TZ"),
    ("SELECT DATEDIFF(day, a, b)", "MC-DATEDIFF"),
    ("SELECT LEN(a)", "MC-LEN-TRIM"),
    ("SELECT SCOPE_IDENTITY()", "MC-IDENTITY-FETCH"),
    ("SELECT CAST(Amount AS float) FROM dbo.T", "MC-MONEY-FLOAT"),
    ("SELECT ROUND(x, 2, 1)", "MC-ROUNDING"),
    ("SELECT TRY_CAST(x AS int)", "MC-TRY-CONVERT"),
])
def test_flagged_constructs(sql, rule):
    assert rule in t(sql)[1]


def test_oracle_empty_string_flag():
    assert "MC-EMPTY-STRING" in t("SELECT a FROM t WHERE b = ''", "oracle")[1]


def test_variables_are_substituted():
    out, _ = t("UPDATE dbo.Accounts SET Balance = Balance - @Amount WHERE AccountId = @Id",
               varmap={"@amount": "p_amount", "@id": "p_id"})
    assert out.endswith("WHERE account_id = p_id") and "- p_amount" in out


def test_scope_identity_becomes_lastval():
    assert t("SELECT SCOPE_IDENTITY()")[0] == "SELECT LASTVAL()"


def test_expression_and_condition():
    xl = Translator("oracle", N)
    o = obj()
    assert xl.expression("NVL(v_x, 0) + 1", o, 1, {}) == "COALESCE(v_x, 0) + 1"
    assert xl.condition("v_a > 0 AND v_b IS NULL", o, 1, {}) == "v_a > 0 AND v_b IS NULL"


def test_todo_block_fails_closed():
    inner = todo_block("MC-GOTO", "GOTO", "GOTO done", indent="    ")
    assert "RAISE EXCEPTION 'MIGCONV-TODO [MC-GOTO]" in inner and "--   GOTO done" in inner
    top = todo_block("MC-PARSE", "bad 'x'", "CREATE VIEW v AS ...", toplevel=True)
    assert top.endswith("DO $$ BEGIN RAISE EXCEPTION 'MIGCONV-TODO [MC-PARSE] bad ''x'''; END $$;")
