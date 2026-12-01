-- Live lab SOURCE: SQL Server CoreBanking tables and data (the routines come from examples/tsql/corebanking.sql).
IF DB_ID('CoreBanking') IS NOT NULL BEGIN ALTER DATABASE CoreBanking SET SINGLE_USER WITH ROLLBACK IMMEDIATE; DROP DATABASE CoreBanking; END
GO
CREATE DATABASE CoreBanking COLLATE SQL_Latin1_General_CP1_CI_AS
GO
USE CoreBanking
GO
CREATE TABLE dbo.Branches (BranchCode char(6) PRIMARY KEY, BranchName nvarchar(100) NOT NULL, IFSC char(11) NOT NULL, City nvarchar(60) NULL);
CREATE TABLE dbo.Customers (CustomerId bigint IDENTITY(1,1) PRIMARY KEY, CIF varchar(20) NOT NULL UNIQUE, FullName nvarchar(200) NOT NULL);
CREATE TABLE dbo.Accounts (
    AccountId bigint IDENTITY(1,1) PRIMARY KEY, AccountNumber varchar(20) NOT NULL UNIQUE,
    CustomerId bigint NOT NULL REFERENCES dbo.Customers (CustomerId), BranchCode char(6) NOT NULL REFERENCES dbo.Branches (BranchCode),
    ProductCode varchar(10) NOT NULL, CurrencyCode char(3) NOT NULL,
    Balance decimal(19,4) NOT NULL DEFAULT 0, AvailableBalance decimal(19,4) NOT NULL DEFAULT 0,
    Status char(1) NOT NULL CHECK (Status IN ('A', 'D', 'C')), OpenedOn date NOT NULL DEFAULT CAST(GETDATE() AS date));
CREATE TABLE dbo.Transactions (
    TxnId bigint IDENTITY(1,1) PRIMARY KEY, AccountId bigint NOT NULL REFERENCES dbo.Accounts (AccountId),
    TxnRef uniqueidentifier NOT NULL UNIQUE, TxnType char(2) NOT NULL, Amount money NOT NULL CHECK (Amount <> 0),
    CurrencyCode char(3) NOT NULL, BookingTs datetimeoffset(7) NOT NULL, ValueDate date NOT NULL, ChannelCode varchar(10) NOT NULL);
CREATE TABLE dbo.AuditTrail (
    AuditId bigint IDENTITY(1,1) PRIMARY KEY, TableName nvarchar(128) NOT NULL, RecordId bigint NOT NULL,
    Action char(1) NOT NULL, ChangedAt datetime2(3) NOT NULL DEFAULT SYSUTCDATETIME());
GO
INSERT dbo.Branches VALUES ('BR0001', N'Mumbai Fort', 'BANK0000001', N'Mumbai');
INSERT dbo.Customers (CIF, FullName) VALUES ('CIF1', N'A'), ('CIF2', N'B');
INSERT dbo.Accounts (AccountNumber, CustomerId, BranchCode, ProductCode, CurrencyCode, Balance, AvailableBalance, Status)
VALUES ('ACC1', 1, 'BR0001', 'SAVINGS', 'INR', 1000, 1000, 'A'),
       ('ACC2', 2, 'BR0001', 'SAVINGS', 'INR', 50, 50, 'A'),
       ('ACC3', 2, 'BR0001', 'CURRENT', 'USD', 10, 10, 'A');
GO
