-- Live lab TARGET data: the same rows as sqlserver_setup.sql and oracle_setup.sql.
INSERT INTO core.branches VALUES ('BR0001', 'Mumbai Fort', 'BANK0000001', 'Mumbai');
INSERT INTO core.customers (cif, full_name) VALUES ('CIF1', 'A'), ('CIF2', 'B');
INSERT INTO core.accounts (account_number, customer_id, branch_code, product_code, currency_code, balance,
                           available_balance, status)
VALUES ('ACC1', 1, 'BR0001', 'SAVINGS', 'INR', 1000, 1000, 'A'),
       ('ACC2', 2, 'BR0001', 'SAVINGS', 'INR', 50, 50, 'A'),
       ('ACC3', 2, 'BR0001', 'CURRENT', 'USD', 10, 10, 'A');
INSERT INTO loans.loan_accounts VALUES
    (1001, 1, 'HOME', 'BR0001', 100000.00, 12.0000, 12, '2024-01-31 12:00:00', 'ACTIVE'),
    (1002, 2, 'AUTO', 'BR0001', 50000.00, 0, 10, '2024-03-15 09:00:00', 'ACTIVE');
