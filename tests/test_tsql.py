import pytest

from migconv.lexer import tokenize
from migconv.naming import Naming
from migconv.objects import find_objects
from migconv.tsql import Block, If, Parser, Stmt, TryCatch, TsqlConverter, While


def parse(text):
    return Parser(tokenize(text)).block()


def kinds(nodes):
    return [type(n).__name__ if not isinstance(n, Stmt) else n.kind for n in nodes]


# ---------------------------------------------------------------- statement splitting (no ';' in T-SQL)
@pytest.mark.parametrize(("text", "expected"), [
    ("SET @a = 1 SET @b = 2", ["SET", "SET"]),
    ("UPDATE t SET a = 1 WHERE b = 2 SET @x = 1", ["UPDATE", "SET"]),
    ("INSERT INTO t (a) SELECT a FROM u SELECT 1", ["INSERT", "SELECT"]),
    ("SELECT a FROM t UNION ALL SELECT b FROM u", ["SELECT"]),
    ("SELECT a FROM t WITH (NOLOCK) WHERE a = 1 DELETE FROM u", ["SELECT", "DELETE"]),
    ("SELECT CASE WHEN a = 1 THEN 'x' ELSE 'y' END FROM t SELECT 2", ["SELECT", "SELECT"]),
    ("DECLARE c CURSOR FOR SELECT a FROM t OPEN c", ["DECLARE", "OPEN"]),
    ("MERGE t USING s ON t.id = s.id WHEN MATCHED THEN UPDATE SET v = s.v WHEN NOT MATCHED THEN INSERT (id) VALUES (s.id); SELECT 1",
     ["MERGE", "SELECT"]),
    ("WITH x AS (SELECT 1 AS a) SELECT a FROM x SET @y = 1", ["SELECT", "SET"]),
    ("BEGIN TRAN UPDATE t SET a = 1 COMMIT", ["BEGIN", "UPDATE", "COMMIT"]),
])
def test_statement_splitting(text, expected):
    assert kinds(parse(text)) == expected


def test_control_flow_tree():
    tree = parse("""
        IF @a > 0 BEGIN SET @b = 1 SET @c = 2 END ELSE IF @a < 0 SET @b = -1 ELSE SET @b = 0
        WHILE @i < 10 BEGIN SET @i += 1 IF @i = 5 BREAK END
        BEGIN TRY SELECT 1 END TRY BEGIN CATCH THROW; END CATCH
        BEGIN SELECT 2 END""")
    assert [type(n).__name__ for n in tree] == ["If", "While", "TryCatch", "Block"]
    first: If = tree[0]
    assert len(first.then) == 2 and isinstance(first.other[0], If)
    assert isinstance(tree[1], While) and isinstance(tree[2], TryCatch) and isinstance(tree[3], Block)


# ---------------------------------------------------------------- conversion of the sample library
def test_all_samples_convert(by_name):
    for name in ("dbo.fn_AvailableBalance", "dbo.usp_TransferFunds", "dbo.usp_PostMonthlyInterest",
                 "dbo.usp_GetStatement", "dbo.trg_Transactions_Audit", "dbo.vw_AccountBalances"):
        assert by_name[name].status in ("converted", "converted, review"), name


def test_function(by_name):
    t = by_name["dbo.fn_AvailableBalance"].target_text
    assert "CREATE OR REPLACE FUNCTION core.fn_available_balance(" in t
    assert "RETURNS numeric(19,4)" in t and "RETURN COALESCE(v_available, 0);" in t
    assert "SELECT available_balance INTO v_available FROM core.accounts" in t


def test_transfer_parameters_and_transactions(by_name):
    o = by_name["dbo.usp_TransferFunds"]
    t = o.target_text
    assert "p_amount numeric(19,4)" in t and "p_channel varchar(10) DEFAULT 'NEFT'" in t
    assert "INOUT p_txn_ref uuid DEFAULT NULL" in t and "INOUT p_return_code integer DEFAULT NULL" in t
    assert "FOR UPDATE;" in t  # UPDLOCK
    assert "EXCEPTION WHEN OTHERS THEN" in t and "RAISE;" in t
    assert "-- BEGIN TRANSACTION (removed" in t and "-- COMMIT TRANSACTION (removed" in t
    assert "GET DIAGNOSTICS v_rowcount = ROW_COUNT;" in t and "IF v_rowcount = 0 THEN" in t
    assert "MESSAGE = 'Insufficient funds'" in t
    rules = {i.rule for i in o.issues}
    assert {"MC-TRY-CATCH", "MC-TXN-CONTROL", "MC-LOCK-HINT", "MC-MONEY-TYPE", "MC-RETURN-CODE"} <= rules


def test_cursor_loop(by_name):
    t = by_name["dbo.usp_PostMonthlyInterest"].target_text
    assert "acct CURSOR FOR SELECT account_id, balance, currency_code FROM core.accounts" in t
    assert "WHILE FOUND LOOP" in t and "FETCH acct INTO v_account_id, v_balance, v_currency;" in t
    assert "v_posted := 0;" in t and "v_posted := v_posted + (1);" in t
    assert "RAISE NOTICE '%', 'Interest posted to ' || CAST(v_posted AS VARCHAR(10)) || ' accounts';" in t
    assert "p_return_code := v_posted;" in t


def test_result_set_becomes_refcursor(by_name):
    t = by_name["dbo.usp_GetStatement"].target_text
    assert "INOUT p_result refcursor DEFAULT NULL" in t and "OPEN p_result FOR SELECT" in t
    assert "RAISE EXCEPTION 'Account % not found', p_account_id;" in t


def test_temp_tables_and_fail_closed_update(by_name):
    o = by_name["dbo.usp_EndOfDay"]
    assert "CREATE TEMP TABLE daily_totals ON COMMIT DROP AS SELECT" in o.target_text
    assert "RAISE EXCEPTION 'MIGCONV-TODO [MC-UPDATE-FROM-ALIAS]" in o.target_text
    assert o.status == "needs manual work" and o.todo_count == 1


def test_dynamic_sql(by_name):
    o = by_name["dbo.usp_SearchTransactions"]
    assert o.status == "needs manual work" and any(i.rule == "MC-DYNAMIC-SQL-TEXT" for i in o.issues)
    assert "OPEN p_result FOR EXECUTE v_sql;" in o.target_text
    assert "v_sql := v_sql || ' ORDER BY ' || p_sort_by;" in o.target_text
    assert any(i.rule == "MC-DYNAMIC-SQL" and i.banking_risk for i in o.issues)


def test_error_variable_fails_closed(by_name):
    o = by_name["dbo.usp_FlagDormantAccounts"]
    assert "MIGCONV-TODO [MC-ERROR-VAR]" in o.target_text and o.status == "needs manual work"


def test_trigger_uses_transition_tables(by_name):
    t = by_name["dbo.trg_Transactions_Audit"].target_text
    assert "RETURNS trigger" in t and "FROM inserted;" in t
    assert "REFERENCING NEW TABLE AS inserted" in t and "FOR EACH STATEMENT EXECUTE FUNCTION" in t
    assert "AFTER INSERT ON core.transactions" in t


def test_view(by_name):
    assert by_name["dbo.vw_AccountBalances"].target_text.startswith("CREATE OR REPLACE VIEW core.vw_account_balances AS")


def snippet(body, params="", name="p"):
    src = find_objects(f"CREATE PROCEDURE dbo.{name} {params}\nAS\nBEGIN\n{body}\nEND\nGO", dialect="tsql")[0]
    return TsqlConverter(Naming({"dbo": "core"}, snake_case=True)).convert(src)


@pytest.mark.parametrize(("body", "expected"), [
    ("PRINT 'hello'", "RAISE NOTICE '%', 'hello';"),
    ("RAISERROR('low', 5, 1)", "RAISE NOTICE 'low';"),
    ("THROW 50001, 'Bad', 1;", "RAISE EXCEPTION USING ERRCODE = 'P0001', MESSAGE = 'Bad', DETAIL = 'error 50001';"),
    ("EXEC dbo.usp_Other @A = 1, @B = 'x'", "CALL core.usp_other(p_a => 1, p_b => 'x');"),
    ("DECLARE @r int EXEC @r = dbo.usp_Other 5", "CALL core.usp_other(5, p_return_code => v_r);"),
    ("CREATE TABLE #Work (Id int, Amt money)", "CREATE TEMP TABLE work (id INT, amt DECIMAL(19, 4)) ON COMMIT DROP;"),
    ("DROP TABLE #Work", "DROP TABLE IF EXISTS work;"),
    ("DECLARE @t TABLE (Id int)", "CREATE TEMP TABLE v_t (id INT) ON COMMIT DROP;"),
    ("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE", "-- SET TRANSACTION ISOLATION LEVEL SERIALIZABLE"),
    ("WHILE 1 = 1 BEGIN BREAK END", "EXIT;"),
    ("SELECT @a = 1, @b = 2", "v_b := 2;"),
    ("SELECT Id INTO #Ids FROM dbo.Accounts", "CREATE TEMP TABLE ids ON COMMIT DROP AS SELECT id FROM core.accounts;"),
])
def test_statement_forms(body, expected):
    assert expected in snippet(body).target_text


@pytest.mark.parametrize(("body", "rule"), [
    ("GOTO done", "MC-GOTO"),
    ("WAITFOR DELAY '00:00:05'", "MC-UNSUPPORTED-SQL"),
    ("EXEC sp_executesql @sql, N'@p int', @p = 1", "MC-DYNAMIC-SQL"),
    ("EXEC xp_cmdshell 'dir'", "MC-UNSUPPORTED-SQL"),
    ("INSERT INTO #t EXEC dbo.usp_X", "MC-UNSUPPORTED-SQL"),
    ("SAVE TRANSACTION sp1", "MC-UNSUPPORTED-SQL"),
])
def test_unsupported_statements_fail_closed(body, rule):
    o = snippet(body)
    assert f"MIGCONV-TODO [{rule}]" in o.target_text and o.status == "needs manual work"


def test_parameters_after_default_get_default():
    o = snippet("SELECT 1", "@A int = 1, @B int")
    assert "p_b integer DEFAULT NULL" in o.target_text


def test_table_valued_function_is_refused():
    src = find_objects("CREATE FUNCTION dbo.tvf(@a int) RETURNS TABLE AS RETURN (SELECT @a AS x)\nGO", dialect="tsql")[0]
    o = TsqlConverter(Naming()).convert(src)
    assert o.status == "needs manual work" and "DO $$ BEGIN RAISE EXCEPTION" in o.target_text


def test_instead_of_trigger_is_refused():
    src = find_objects("CREATE TRIGGER dbo.t ON dbo.v INSTEAD OF INSERT AS BEGIN SELECT 1 END\nGO", dialect="tsql")[0]
    assert TsqlConverter(Naming()).convert(src).status == "needs manual work"


def test_multi_event_trigger_creates_one_trigger_per_event():
    src = find_objects("CREATE TRIGGER dbo.trg ON dbo.Accounts AFTER INSERT, UPDATE AS BEGIN SELECT 1 FROM inserted END\nGO",
                       dialect="tsql")[0]
    t = TsqlConverter(Naming({"dbo": "core"})).convert(src).target_text
    assert "CREATE TRIGGER trg_insert" in t and "CREATE TRIGGER trg_update" in t
    assert "REFERENCING NEW TABLE AS inserted OLD TABLE AS deleted" in t
