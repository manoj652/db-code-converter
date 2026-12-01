"""Deploy the converted banking code on a real PostgreSQL and run it.

Uses MIGCONV_PG_DSN (CI service container) or a throwaway pgserver instance; skipped if neither exists.
"""

from decimal import Decimal

import psycopg
import pytest
import yaml
from conftest import SCHEMA

from migconv.compile import compile_check
from migconv.convert import DEPLOY_ORDER
from migconv.verify import run_cases

pytestmark = pytest.mark.postgres


@pytest.fixture(scope="module")
def db(pg_dsn, bank_run):
    with psycopg.connect(pg_dsn, autocommit=True) as c:
        c.execute(SCHEMA.read_text(encoding="utf-8"))
        for o in sorted(bank_run.objects, key=lambda x: (DEPLOY_ORDER.get(x.kind, 9), x.target_fqn)):
            if "DO $$ BEGIN RAISE" not in o.target_text:
                c.execute(o.target_text)
        c.execute("""
            INSERT INTO core.branches VALUES ('BR0001', 'Mumbai Fort', 'BANK0000001', 'Mumbai');
            INSERT INTO core.customers (cif, full_name) VALUES ('CIF1', 'A'), ('CIF2', 'B');
            INSERT INTO core.accounts (account_number, customer_id, branch_code, product_code, currency_code,
                                       balance, available_balance, status)
            VALUES ('ACC1', 1, 'BR0001', 'SAVINGS', 'INR', 1000, 1000, 'A'),
                   ('ACC2', 2, 'BR0001', 'SAVINGS', 'INR', 50, 50, 'A'),
                   ('ACC3', 2, 'BR0001', 'CURRENT', 'USD', 10, 10, 'A');
            INSERT INTO loans.loan_accounts VALUES
                (1001, 1, 'HOME', 'BR0001', 100000.00, 12.0000, 12, '2024-01-31 12:00:00', 'ACTIVE'),
                (1002, 2, 'AUTO', 'BR0001', 50000.00, 0, 10, '2024-03-15 09:00:00', 'ACTIVE');""")
        yield c


def balances(c):
    return dict(c.execute("SELECT account_id, balance FROM core.accounts ORDER BY 1").fetchall())


def test_transfer_moves_money_and_audits(db):
    ref, rc = db.execute("CALL core.usp_transfer_funds(1, 2, 250.50, 'UPI', NULL)").fetchone()
    assert rc == 0 and ref is not None
    assert balances(db)[1] == Decimal("749.5000") and balances(db)[2] == Decimal("300.5000")
    assert db.execute("SELECT count(*) FROM core.transactions").fetchone()[0] == 2
    assert db.execute("SELECT count(*) FROM core.audit_trail WHERE table_name = 'Transactions'").fetchone()[0] == 2


@pytest.mark.parametrize(("args", "message"), [
    ("1, 2, 99999, 'UPI', NULL", "Insufficient funds"),
    ("1, 1, 10, 'UPI', NULL", "Source and destination accounts are the same"),
    ("1, 3, 10, 'UPI', NULL", "Cross-currency transfers go through the FX desk"),
    ("1, 2, -5, 'UPI', NULL", "Amount must be positive"),
    ("99, 2, 10, 'UPI', NULL", "Source account not found or inactive"),
])
def test_transfer_rules_roll_back(db, args, message):
    before = balances(db)
    with pytest.raises(psycopg.errors.RaiseException, match=message):
        db.execute(f"CALL core.usp_transfer_funds({args})")
    assert balances(db) == before


def test_monthly_interest(db):
    before = balances(db)
    posted, = db.execute("CALL core.usp_post_monthly_interest(current_date, 6.0)").fetchone()
    after = balances(db)
    assert posted == 2  # savings accounts only
    for acc, bal in before.items():
        expected = (bal * Decimal("6.0") / 100 / 12).quantize(Decimal("0.01"), rounding="ROUND_HALF_UP")
        assert after[acc] == (bal + expected if acc in (1, 2) else bal)


def test_available_balance_function_and_view(db):
    assert db.execute("SELECT core.fn_available_balance(1)").fetchone()[0] == balances(db)[1]
    assert db.execute("SELECT core.fn_available_balance(999)").fetchone()[0] == 0
    assert db.execute("SELECT count(*) FROM core.vw_account_balances").fetchone()[0] == 2


def test_statement_refcursor(db):
    with db.transaction():
        rc, cur = db.execute("CALL core.usp_get_statement(1, current_date - 1, current_date + 1, NULL, NULL)").fetchone()
        rows = db.execute(f'FETCH ALL FROM "{cur}"').fetchall()
    assert rc == 0 and rows and rows[0][2] == "DR"


def test_unconverted_dynamic_sql_text_fails_at_run_time(db, by_name):
    # why MC-DYNAMIC-SQL-TEXT is an error: the SQL inside the strings still names dbo.Transactions
    assert by_name["dbo.usp_SearchTransactions"].status == "needs manual work"
    with pytest.raises(psycopg.errors.UndefinedTable), db.transaction():
        db.execute("CALL core.usp_search_transactions(1, NULL, 'TxnId', NULL)")


def test_fail_closed_path_raises(db):
    with pytest.raises(psycopg.errors.RaiseException, match="MIGCONV-TODO"):
        db.execute("CALL core.usp_end_of_day(current_date, NULL)")


def test_emi_matches_the_textbook_value(db):
    assert db.execute("SELECT loan_pkg.calc_emi(100000, 12, 12)").fetchone()[0] == Decimal("8884.88")
    assert db.execute("SELECT loan_pkg.calc_emi(50000, 0, 10)").fetchone()[0] == Decimal("5000.00")


def test_schedule_builder(db):
    db.execute("CALL loan_pkg.build_schedule(1001)")
    rows = db.execute("SELECT installment_no, due_date, emi_amt, principal_component, interest_component "
                      "FROM loans.repayment_schedule WHERE loan_id = 1001 ORDER BY 1").fetchall()
    assert len(rows) == 12 and all(r[2] == Decimal("8884.88") for r in rows)
    assert rows[0][4] == Decimal("1000.00")  # first month's interest on 1,00,000 at 12%
    assert abs(sum(r[3] for r in rows) - Decimal("100000")) < Decimal("1.00")
    # ADD_MONTHS difference made visible: Jan 31 + 1 month -> Feb 29 (Oracle: Feb 29), Feb 29 + 1 -> Mar 31 in Oracle
    assert str(rows[0][1].date()) == "2024-02-29"


def test_schedule_for_missing_loan_raises(db):
    with pytest.raises(psycopg.errors.RaiseException, match="Loan 4242 not found"):
        db.execute("CALL loan_pkg.build_schedule(4242)")


def test_accrual_session_state_and_logger(db):
    count, = db.execute("CALL loan_pkg.accrue_interest(now()::timestamp(0), NULL)").fetchone()
    assert count == 2
    assert db.execute("SELECT count(*) FROM loans.interest_accruals").fetchone()[0] == 2
    assert db.execute("SELECT current_setting('loan_pkg.g_last_accrual', true)").fetchone()[0]
    assert db.execute("SELECT count(*) FROM loans.loan_audit_log WHERE message LIKE 'Accrued%'").fetchone()[0] == 1


def test_status_trigger_and_close(db):
    db.execute("UPDATE loans.repayment_schedule SET paid_flag = 'Y' WHERE loan_id = 1001")
    closed, = db.execute("CALL loans.close_paid_loans(NULL)").fetchone()
    assert closed == 2  # 1001 fully paid; 1002 never had a schedule
    msgs = [r[0] for r in db.execute("SELECT message FROM loans.loan_audit_log WHERE message LIKE 'Status%'")]
    assert msgs == ["Status ACTIVE -> CLOSED", "Status ACTIVE -> CLOSED"]
    assert db.execute("SELECT loans.outstanding_principal(1001)").fetchone()[0] == 0


def test_compile_check_reports_every_object(pg_dsn, bank_run):
    info = compile_check(bank_run, pg_dsn, SCHEMA)
    assert info["committed"] is False and info["server"].startswith("PostgreSQL")
    ok = {o.fqn for o in bank_run.objects if o.compiled}
    failed = {o.fqn for o in bank_run.objects if o.compiled is False}
    assert failed == {"loans.v_overdue"} and len(ok) == 19


def test_equivalence_harness(pg_dsn, tmp_path):
    cases = {
        "source": {"engine": "postgres", "dsn": pg_dsn},
        "target": {"engine": "postgres", "dsn": pg_dsn},
        "cases": [
            {"name": "transfer", "source": "CALL core.usp_transfer_funds(1, 2, 10, 'UPI', NULL)",
             "target": "CALL core.usp_transfer_funds(1, 2, 10, 'UPI', NULL)",
             "check": {"source": "SELECT account_id, balance FROM core.accounts ORDER BY 1",
                       "target": "SELECT account_id, balance FROM core.accounts ORDER BY 1"}},
            {"name": "insufficient funds", "expect_error": True,
             "source": "CALL core.usp_transfer_funds(1, 2, 1e9, 'UPI', NULL)",
             "target": "CALL core.usp_transfer_funds(1, 2, 1e9, 'UPI', NULL)"},
            {"name": "deliberate mismatch", "source": "SELECT 1", "target": "SELECT 1",
             "check": {"source": "SELECT 1.00", "target": "SELECT 2"}},
        ],
    }
    p = tmp_path / "cases.yaml"
    p.write_text(yaml.safe_dump(cases))
    res = {r.name: r for r in run_cases(p)}
    assert res["transfer"].passed and res["insufficient funds"].passed
    assert not res["deliberate mismatch"].passed and "1 vs 2" in res["deliberate mismatch"].detail
