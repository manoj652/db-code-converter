-- Eval scenarios (Oracle): constructs migconv fails closed on, which the agent must fix.
CREATE OR REPLACE PROCEDURE loans.latest_loan(p_branch VARCHAR2, p_loan OUT NUMBER) IS
BEGIN
  SELECT loan_id INTO p_loan FROM loans.loan_accounts
   WHERE branch_code = p_branch AND ROWNUM <= 1
   ORDER BY disbursed_on DESC;
END latest_loan;
/

CREATE OR REPLACE VIEW loans.v_unpaid AS
SELECT l.loan_id, s.installment_no
  FROM loans.loan_accounts l, loans.repayment_schedule s
 WHERE s.loan_id(+) = l.loan_id
   AND s.paid_flag(+) = 'N';
/

CREATE OR REPLACE PACKAGE loans.ops_log AS
  PROCEDURE note(p_loan_id IN NUMBER, p_message IN VARCHAR2);
END ops_log;
/

CREATE OR REPLACE PACKAGE BODY loans.ops_log AS
  PROCEDURE note(p_loan_id IN NUMBER, p_message IN VARCHAR2) IS
    PRAGMA AUTONOMOUS_TRANSACTION;
  BEGIN
    INSERT INTO loans.loan_audit_log (loan_id, message, logged_at) VALUES (p_loan_id, p_message, SYSDATE);
    COMMIT;
  END note;
END ops_log;
/
