-- Sandbox data for the conversion agent's equivalence cases (tests/evals/cases.yaml).
-- Loaded once into the disposable sandbox database; every case runs in a transaction that is rolled back.
INSERT INTO core.branches VALUES ('BR0001', 'Mumbai Fort', 'BANK0000001', 'Mumbai');
INSERT INTO core.customers (cif, full_name) VALUES ('CIF1', 'A'), ('CIF2', 'B');
INSERT INTO core.accounts (account_number, customer_id, branch_code, product_code, currency_code, balance,
                           available_balance, status)
VALUES ('ACC1', 1, 'BR0001', 'SAVINGS', 'INR', 1000.00, 900.00, 'A'),   -- holds pending: available lags ledger
       ('ACC2', 2, 'BR0001', 'SAVINGS', 'INR', 50.00, 50.00, 'A'),
       ('ACC3', 2, 'BR0001', 'CURRENT', 'USD', 10.00, 7.50, 'A'),
       ('ACC4', 1, 'BR0001', 'SAVINGS', 'INR', 20.00, 5.00, 'D');      -- dormant: end of day leaves it alone
INSERT INTO core.transactions (account_id, txn_ref, txn_type, amount, currency_code, booking_ts, value_date, channel_code)
VALUES (1, gen_random_uuid(), 'CR', 100.00, 'INR', now() - interval '3 days', CURRENT_DATE - 3, 'UPI'),
       (2, gen_random_uuid(), 'DR', -25.00, 'INR', TIMESTAMPTZ '2020-01-15 10:00:00+00', DATE '2020-01-15', 'NEFT');
INSERT INTO loans.loan_accounts VALUES
    (1001, 1, 'HOME', 'BR0001', 100000.00, 12.0000, 12, '2024-01-31 12:00:00', 'ACTIVE'),
    (1002, 2, 'AUTO', 'BR0001', 50000.00, 0, 10, '2024-03-15 09:00:00', 'ACTIVE'),
    (1003, 2, 'GOLD', 'BR0001', 20000.00, 9.5000, 6, '2024-06-01 09:00:00', 'ACTIVE');  -- no schedule yet
INSERT INTO loans.repayment_schedule VALUES
    (1001, 1, '2024-02-29 00:00:00', 8884.88, 7884.88, 1000.00, 'Y'),
    (1001, 2, '2024-03-31 00:00:00', 8884.88, 7963.73, 921.15, 'N'),
    (1002, 1, '2024-04-15 00:00:00', 5000.00, 5000.00, 0.00, 'N'),
    (1002, 2, '2024-05-15 00:00:00', 5000.00, 5000.00, 0.00, 'Y');
INSERT INTO core.audit_trail (table_name, record_id, action, changed_at) VALUES
    ('transactions', 1, 'I', '2024-01-10 10:00:00'),
    ('transactions', 2, 'I', '2024-02-10 10:00:00'),
    ('transactions', 3, 'I', '2024-03-10 10:00:00'),
    ('transactions', 4, 'I', '2026-11-30 10:00:00');
