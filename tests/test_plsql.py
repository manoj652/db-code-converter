import pytest

from migconv.lexer import tokenize
from migconv.naming import Naming
from migconv.objects import find_objects
from migconv.plsql import PlsqlConverter, _block_end, _members, _segments


def conv(text):
    objs = find_objects(text, dialect="oracle")
    return PlsqlConverter(Naming({"LOANS": "loans"})).convert_all(objs)


def proc(body, decl="", params="(p_id NUMBER)", kind="PROCEDURE", ret=""):
    return conv(f"CREATE OR REPLACE {kind} loans.p{params}{ret} IS\n{decl}\nBEGIN\n{body}\nEND;\n/\n")[0]


def test_package_becomes_schema(by_name):
    spec = by_name["loans.loan_pkg"]
    assert spec.kind == "package" and spec.target_fqn == "loan_pkg"
    assert "CREATE SCHEMA IF NOT EXISTS loan_pkg;" in spec.target_text
    assert "c_max_tenure = 360" in spec.target_text
    members = {k for k in by_name if k.startswith("loans.loan_pkg.")}
    assert members == {"loans.loan_pkg.calc_emi", "loans.loan_pkg.log_event", "loans.loan_pkg.build_schedule",
                       "loans.loan_pkg.accrue_interest"}


def test_emi_function_keeps_exact_decimal_maths(by_name):
    t = by_name["loans.loan_pkg.calc_emi"].target_text
    assert "CREATE OR REPLACE FUNCTION loan_pkg.calc_emi(" in t and "p_months integer" in t
    assert "RETURNS numeric" in t and "#variable_conflict use_column" in t
    assert "DOUBLE" not in t.upper() and "CAST(p_principal AS DECIMAL) / p_months" in t


def test_build_schedule(by_name):
    o = by_name["loans.loan_pkg.build_schedule"]
    t = o.target_text
    assert "p_loan_id loans.loan_accounts.loan_id%type" in t and "v_loan loans.loan_accounts%rowtype;" in t
    assert "SELECT * INTO STRICT v_loan FROM loans.loan_accounts" in t
    assert "IF v_loan.tenure_months > (360) THEN" in t  # package constant inlined
    assert "V_EMI := LOAN_PKG.CALC_EMI(" in t.upper()
    assert "FOR i IN 1 .. v_loan.tenure_months LOOP" in t and "END LOOP;" in t
    assert "INTERVAL '1 MONTH'" in t and "DATE_TRUNC('DAY', v_loan.disbursed_on)" in t
    assert "HINT = 'ORA-20011'" in t and "WHEN no_data_found THEN" in t
    assert {"MC-SELECT-INTO-STRICT", "MC-ADD-MONTHS", "MC-RAISE", "MC-OUTPUT"} <= {i.rule for i in o.issues}


def test_autonomous_logger_is_flagged(by_name):
    o = by_name["loans.loan_pkg.log_event"]
    assert "-- COMMIT (removed: autonomous transaction not available" in o.target_text
    assert any(i.rule == "MC-AUTONOMOUS" and i.severity == "error" for i in o.issues)
    assert o.status == "needs manual work"


def test_accrual_uses_session_state_and_cursor_loop(by_name):
    t = by_name["loans.loan_pkg.accrue_interest"].target_text
    assert "INOUT p_count numeric DEFAULT NULL" in t
    assert "c_active CURSOR FOR SELECT" in t and "FOR r IN c_active LOOP" in t
    assert "NEXTVAL('loans.accrual_seq')" in t
    assert "PERFORM set_config('loan_pkg.g_last_accrual'" in t
    assert "CALL loan_pkg.log_event(NULL, 'Accrued interest for ' || p_count || ' loans');" in t


def test_rowcount_and_dbms_output(by_name):
    t = by_name["loans.close_paid_loans"].target_text
    assert "GET DIAGNOSTICS p_closed = ROW_COUNT;" in t and "RAISE NOTICE '%', p_closed || ' loans closed';" in t


def test_row_trigger(by_name):
    t = by_name["loans.trg_loan_status_hist"].target_text
    assert "IF NEW.status <> OLD.status THEN" in t and "RETURN NEW;" in t
    assert "BEFORE UPDATE OF STATUS ON loans.loan_accounts" in t and "FOR EACH ROW" in t


def test_outer_join_view_and_bulk_fail_closed(by_name):
    v = by_name["loans.v_overdue"]
    assert v.status == "needs manual work" and "DO $$ BEGIN RAISE EXCEPTION 'MIGCONV-TODO [MC-OUTER-JOIN-PLUS]" in v.target_text
    b = by_name["loans.bulk_mark_paid"]
    assert b.target_text.count("MIGCONV-TODO [MC-BULK]") == 4 and b.todo_count == 2
    assert "v_nums numeric[];" in b.target_text


def test_dynamic_sql_literal_is_converted(by_name):
    t = by_name["loans.find_loans"].target_text
    assert "WHERE branch_code = $1 LIMIT 100'" in t
    assert "OPEN p_result FOR EXECUTE v_sql USING p_branch;" in t
    assert "INOUT p_result refcursor DEFAULT NULL" in t


@pytest.mark.parametrize(("body", "expected"), [
    ("NULL;", "NULL;"),
    ("RAISE;", "RAISE;"),
    ("EXIT WHEN c%NOTFOUND;", "EXIT WHEN NOT FOUND;"),
    ("DBMS_OUTPUT.PUT_LINE('x');", "RAISE NOTICE '%', 'x';"),
    ("v := NVL(p_id, 0);", "v := COALESCE(p_id, 0);"),
    ("EXECUTE IMMEDIATE 'DELETE FROM t WHERE id = :1' USING p_id;", "EXECUTE 'DELETE FROM t WHERE id = $1' USING p_id;"),
    ("UPDATE t SET a = 1 WHERE id = p_id;", "UPDATE t SET a = 1 WHERE id = p_id;"),
    ("other_proc(p_id, 'x');", "CALL other_proc(p_id, 'x');"),
    ("loans.other_proc(a => p_id);", "CALL loans.other_proc(a => p_id);"),
    ("COMMIT;", "COMMIT;"),
    ("FOR r IN (SELECT id FROM t) LOOP NULL; END LOOP;", "FOR r IN SELECT id FROM t LOOP"),
    ("WHILE v < 3 LOOP v := v + 1; END LOOP;", "WHILE v < 3 LOOP"),
    ("IF p_id > 0 THEN v := 1; ELSIF p_id < 0 THEN v := -1; ELSE v := 0; END IF;", "ELSIF p_id < 0 THEN"),
    ("BEGIN v := 1; EXCEPTION WHEN DUP_VAL_ON_INDEX THEN NULL; END;", "WHEN unique_violation THEN"),
    ("BEGIN v := 1; EXCEPTION WHEN ZERO_DIVIDE OR VALUE_ERROR THEN NULL; END;", "WHEN division_by_zero OR data_exception THEN"),
])
def test_statement_forms(body, expected):
    o = proc(body, decl="v NUMBER;")
    assert expected in o.target_text, o.target_text


def test_record_loop_variable_is_declared():
    assert "r record;" in proc("FOR r IN (SELECT id FROM t) LOOP NULL; END LOOP;").target_text


@pytest.mark.parametrize(("body", "rule"), [
    ("CASE v WHEN 1 THEN NULL; END CASE;", "MC-UNSUPPORTED-SQL"),
    ("GOTO l1;", "MC-GOTO"),
    ("RAISE e_custom;", "MC-UNSUPPORTED-SQL"),
    ("SAVEPOINT a;", "MC-TXN-CONTROL"),
    ("SELECT a BULK COLLECT INTO v FROM t;", "MC-BULK"),
    ("v := DBMS_RANDOM.VALUE;", "MC-UNSUPPORTED-SQL"),
])
def test_unsupported_statements(body, rule):
    o = proc(body, decl="v NUMBER;")
    assert f"MIGCONV-TODO [{rule}]" in o.target_text


def test_commit_in_function_is_refused():
    o = proc("COMMIT; RETURN 1;", kind="FUNCTION", ret=" RETURN NUMBER")
    assert "MIGCONV-TODO [MC-FUNC-TXN]" in o.target_text


def test_function_with_out_param():
    o = proc("p_out := 1; RETURN 2;", params="(p_in NUMBER, p_out OUT NUMBER)", kind="FUNCTION", ret=" RETURN NUMBER")
    assert "OUT p_out numeric" in o.target_text and "RETURNS numeric" in o.target_text


def test_trigger_with_inserting_predicate():
    o = conv("CREATE OR REPLACE TRIGGER loans.t AFTER INSERT OR DELETE ON loans.x FOR EACH ROW\n"
             "BEGIN IF INSERTING THEN NULL; END IF; END;\n/\n")[0]
    assert "IF TG_OP = 'INSERT' THEN" in o.target_text.upper() and "RETURN NULL;" in o.target_text
    assert "AFTER INSERT OR DELETE ON loans.x" in o.target_text


def test_segments_and_block_end():
    segs = [s for s, _ in _segments(tokenize("IF a = 1 THEN x := CASE WHEN b THEN 1 ELSE 2 END; END IF; LOOP EXIT; END LOOP;"))]
    assert segs == ["IF a = 1 THEN", "x := CASE WHEN b THEN 1 ELSE 2 END", "END IF", "LOOP", "EXIT", "END LOOP"]
    toks = tokenize("BEGIN IF x THEN BEGIN NULL; END; END IF; END done;")
    sig = [i for i, t in enumerate(toks) if not t.trivia]
    assert toks[sig[_block_end(toks, sig, 0)]].upper == "END" and _block_end(toks, sig, 0) == len(sig) - 3


def test_members_split():
    body = "PROCEDURE a IS BEGIN NULL; END a; FUNCTION b RETURN NUMBER IS BEGIN IF 1=1 THEN RETURN 1; END IF; RETURN 0; END b;"
    names = [m.split()[1] for m, _ in _members(body)]
    assert names == ["a", "b"]
