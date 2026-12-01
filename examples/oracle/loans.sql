-- Loan book PL/SQL (Oracle 19c). Same LOANS schema as the db-migration-validator demo.
-- A package with session state, EMI maths, a schedule builder, interest accrual, an autonomous
-- audit logger, a row trigger, and a few constructs that must not be converted blindly.

CREATE OR REPLACE PACKAGE loans.loan_pkg AS
  c_max_tenure CONSTANT PLS_INTEGER := 360;
  g_last_accrual DATE;
  FUNCTION calc_emi(p_principal IN NUMBER, p_annual_rate IN NUMBER, p_months IN PLS_INTEGER) RETURN NUMBER;
  PROCEDURE build_schedule(p_loan_id IN loans.loan_accounts.loan_id%TYPE);
  PROCEDURE accrue_interest(p_as_of IN DATE, p_count OUT NUMBER);
  PROCEDURE log_event(p_loan_id IN NUMBER, p_message IN VARCHAR2);
END loan_pkg;
/

CREATE OR REPLACE PACKAGE BODY loans.loan_pkg AS

  FUNCTION calc_emi(p_principal IN NUMBER, p_annual_rate IN NUMBER, p_months IN PLS_INTEGER) RETURN NUMBER IS
    v_r NUMBER;
  BEGIN
    IF p_annual_rate = 0 THEN
      RETURN ROUND(p_principal / p_months, 2);
    END IF;
    v_r := p_annual_rate / 12 / 100;
    RETURN ROUND(p_principal * v_r * POWER(1 + v_r, p_months) / (POWER(1 + v_r, p_months) - 1), 2);
  END calc_emi;

  PROCEDURE log_event(p_loan_id IN NUMBER, p_message IN VARCHAR2) IS
    PRAGMA AUTONOMOUS_TRANSACTION;
  BEGIN
    INSERT INTO loans.loan_audit_log (loan_id, message, logged_at) VALUES (p_loan_id, p_message, SYSDATE);
    COMMIT;
  END log_event;

  PROCEDURE build_schedule(p_loan_id IN loans.loan_accounts.loan_id%TYPE) IS
    v_loan     loans.loan_accounts%ROWTYPE;
    v_emi      NUMBER(18,2);
    v_balance  NUMBER(18,2);
    v_interest NUMBER(18,2);
  BEGIN
    SELECT * INTO v_loan FROM loans.loan_accounts WHERE loan_id = p_loan_id;
    IF v_loan.tenure_months > c_max_tenure THEN
      RAISE_APPLICATION_ERROR(-20010, 'Tenure exceeds the maximum of ' || c_max_tenure || ' months');
    END IF;
    v_emi := calc_emi(v_loan.principal_amt, v_loan.interest_rate, v_loan.tenure_months);
    v_balance := v_loan.principal_amt;
    DELETE FROM loans.repayment_schedule WHERE loan_id = p_loan_id;
    FOR i IN 1 .. v_loan.tenure_months LOOP
      v_interest := ROUND(v_balance * v_loan.interest_rate / 1200, 2);
      INSERT INTO loans.repayment_schedule
        (loan_id, installment_no, due_date, emi_amt, principal_component, interest_component)
      VALUES
        (p_loan_id, i, ADD_MONTHS(TRUNC(v_loan.disbursed_on), i), v_emi, v_emi - v_interest, v_interest);
      v_balance := v_balance - (v_emi - v_interest);
    END LOOP;
    DBMS_OUTPUT.PUT_LINE('Schedule built for loan ' || p_loan_id);
  EXCEPTION
    WHEN NO_DATA_FOUND THEN
      RAISE_APPLICATION_ERROR(-20011, 'Loan ' || p_loan_id || ' not found');
  END build_schedule;

  PROCEDURE accrue_interest(p_as_of IN DATE, p_count OUT NUMBER) IS
    CURSOR c_active IS
      SELECT loan_id, principal_amt, interest_rate FROM loans.loan_accounts WHERE status = 'ACTIVE';
    v_daily NUMBER;
  BEGIN
    p_count := 0;
    FOR r IN c_active LOOP
      v_daily := r.principal_amt * r.interest_rate / 100 / 365;
      INSERT INTO loans.interest_accruals (accrual_id, loan_id, accrual_date, accrued_amt)
      VALUES (loans.accrual_seq.NEXTVAL, r.loan_id, TRUNC(p_as_of), v_daily);
      p_count := p_count + 1;
    END LOOP;
    g_last_accrual := SYSDATE;
    log_event(NULL, 'Accrued interest for ' || p_count || ' loans');
  END accrue_interest;

END loan_pkg;
/

CREATE OR REPLACE FUNCTION loans.outstanding_principal(p_loan_id NUMBER) RETURN NUMBER IS
  v_total NUMBER := 0;
BEGIN
  SELECT NVL(SUM(principal_component), 0) INTO v_total
    FROM loans.repayment_schedule
   WHERE loan_id = p_loan_id AND paid_flag = 'N';
  RETURN v_total;
END outstanding_principal;
/

CREATE OR REPLACE PROCEDURE loans.close_paid_loans(p_closed OUT NUMBER) IS
BEGIN
  UPDATE loans.loan_accounts l SET status = 'CLOSED'
   WHERE status = 'ACTIVE'
     AND NOT EXISTS (SELECT 1 FROM loans.repayment_schedule s
                      WHERE s.loan_id = l.loan_id AND s.paid_flag = 'N');
  p_closed := SQL%ROWCOUNT;
  DBMS_OUTPUT.PUT_LINE(p_closed || ' loans closed');
END close_paid_loans;
/

CREATE OR REPLACE TRIGGER loans.trg_loan_status_hist
BEFORE UPDATE OF status ON loans.loan_accounts
FOR EACH ROW
BEGIN
  IF :NEW.status <> :OLD.status THEN
    INSERT INTO loans.loan_audit_log (loan_id, message)
    VALUES (:NEW.loan_id, 'Status ' || :OLD.status || ' -> ' || :NEW.status);
  END IF;
END;
/

CREATE OR REPLACE VIEW loans.v_overdue AS
SELECT l.loan_id, s.installment_no, s.emi_amt
  FROM loans.loan_accounts l, loans.repayment_schedule s
 WHERE s.loan_id(+) = l.loan_id
   AND s.paid_flag = 'N';
/

CREATE OR REPLACE PROCEDURE loans.bulk_mark_paid(p_loan_id NUMBER, p_upto DATE) IS
  TYPE t_nums IS TABLE OF NUMBER;
  v_nums t_nums;
BEGIN
  SELECT installment_no BULK COLLECT INTO v_nums
    FROM loans.repayment_schedule WHERE loan_id = p_loan_id AND due_date <= p_upto;
  FORALL i IN 1 .. v_nums.COUNT
    UPDATE loans.repayment_schedule SET paid_flag = 'Y'
     WHERE loan_id = p_loan_id AND installment_no = v_nums(i);
END bulk_mark_paid;
/

CREATE OR REPLACE PROCEDURE loans.find_loans(p_branch VARCHAR2, p_result OUT SYS_REFCURSOR) IS
  v_sql VARCHAR2(400);
BEGIN
  v_sql := 'SELECT loan_id, principal_amt FROM loans.loan_accounts WHERE branch_code = :b AND ROWNUM <= 100';
  OPEN p_result FOR v_sql USING p_branch;
END find_loans;
/
