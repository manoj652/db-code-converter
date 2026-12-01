-- CoreBanking stored-code library (SQL Server). Same schema as the db-migration-validator demo:
-- dbo.Accounts, dbo.Transactions, dbo.AuditTrail, dbo.Customers, dbo.Branches.
-- Typical patterns found in bank code bases, including a few that must NOT be converted blindly.

CREATE OR ALTER FUNCTION dbo.fn_AvailableBalance (@AccountId bigint)
RETURNS decimal(19,4)
AS
BEGIN
    DECLARE @Available decimal(19,4);
    SELECT @Available = AvailableBalance FROM dbo.Accounts WHERE AccountId = @AccountId AND Status = 'A';
    RETURN ISNULL(@Available, 0);
END
GO

CREATE OR ALTER PROCEDURE dbo.usp_TransferFunds
    @FromAccountId bigint,
    @ToAccountId   bigint,
    @Amount        money,
    @Channel       varchar(10) = 'NEFT',
    @TxnRef        uniqueidentifier OUTPUT
AS
BEGIN
    SET NOCOUNT ON;
    SET XACT_ABORT ON;
    DECLARE @Available decimal(19,4), @Currency char(3), @ToCurrency char(3);

    IF @Amount <= 0
        THROW 50001, 'Amount must be positive', 1;
    IF @FromAccountId = @ToAccountId
        THROW 50002, 'Source and destination accounts are the same', 1;

    BEGIN TRY
        BEGIN TRANSACTION;

        -- lock the debit account row for the duration of the transfer
        SELECT @Available = AvailableBalance, @Currency = CurrencyCode
        FROM dbo.Accounts WITH (UPDLOCK, ROWLOCK)
        WHERE AccountId = @FromAccountId AND Status = 'A';

        IF @@ROWCOUNT = 0
            THROW 50003, 'Source account not found or inactive', 1;

        SELECT @ToCurrency = CurrencyCode FROM dbo.Accounts WHERE AccountId = @ToAccountId AND Status = 'A';
        IF @ToCurrency IS NULL
            THROW 50004, 'Destination account not found or inactive', 1;
        IF @ToCurrency <> @Currency
            THROW 50005, 'Cross-currency transfers go through the FX desk', 1;
        IF @Available < @Amount
            THROW 50006, 'Insufficient funds', 1;

        UPDATE dbo.Accounts
           SET Balance = Balance - @Amount, AvailableBalance = AvailableBalance - @Amount
         WHERE AccountId = @FromAccountId;

        UPDATE dbo.Accounts
           SET Balance = Balance + @Amount, AvailableBalance = AvailableBalance + @Amount
         WHERE AccountId = @ToAccountId;

        SET @TxnRef = NEWID();
        INSERT INTO dbo.Transactions (AccountId, TxnRef, TxnType, Amount, CurrencyCode, BookingTs, ValueDate, ChannelCode)
        VALUES (@FromAccountId, @TxnRef, 'DR', @Amount, @Currency, SYSDATETIMEOFFSET(), CAST(GETDATE() AS date), @Channel);

        INSERT INTO dbo.Transactions (AccountId, TxnRef, TxnType, Amount, CurrencyCode, BookingTs, ValueDate, ChannelCode)
        VALUES (@ToAccountId, NEWID(), 'CR', @Amount, @Currency, SYSDATETIMEOFFSET(), CAST(GETDATE() AS date), @Channel);

        COMMIT TRANSACTION;
    END TRY
    BEGIN CATCH
        IF @@TRANCOUNT > 0
            ROLLBACK TRANSACTION;
        THROW;
    END CATCH

    RETURN 0;
END
GO

CREATE OR ALTER PROCEDURE dbo.usp_PostMonthlyInterest
    @AsOfDate       date,
    @AnnualRatePct  decimal(9,4)
AS
BEGIN
    SET NOCOUNT ON;
    DECLARE @AccountId bigint, @Balance decimal(19,4), @Currency char(3);
    DECLARE @Interest decimal(19,4);
    DECLARE @Posted int = 0;

    DECLARE acct CURSOR LOCAL FAST_FORWARD FOR
        SELECT AccountId, Balance, CurrencyCode
        FROM dbo.Accounts
        WHERE ProductCode = 'SAVINGS' AND Status = 'A' AND Balance > 0;

    OPEN acct;
    FETCH NEXT FROM acct INTO @AccountId, @Balance, @Currency;
    WHILE @@FETCH_STATUS = 0
    BEGIN
        -- monthly interest, rounded half-up to 2 decimals
        SET @Interest = ROUND(@Balance * @AnnualRatePct / 100 / 12, 2);
        IF @Interest > 0
        BEGIN
            UPDATE dbo.Accounts
               SET Balance = Balance + @Interest, AvailableBalance = AvailableBalance + @Interest
             WHERE AccountId = @AccountId;

            INSERT INTO dbo.Transactions (AccountId, TxnRef, TxnType, Amount, CurrencyCode, BookingTs, ValueDate, ChannelCode)
            VALUES (@AccountId, NEWID(), 'CR', @Interest, @Currency, SYSDATETIMEOFFSET(), @AsOfDate, 'INT');

            SET @Posted += 1;
        END
        FETCH NEXT FROM acct INTO @AccountId, @Balance, @Currency;
    END
    CLOSE acct;
    DEALLOCATE acct;

    PRINT 'Interest posted to ' + CAST(@Posted AS varchar(10)) + ' accounts';
    RETURN @Posted;
END
GO

CREATE OR ALTER PROCEDURE dbo.usp_GetStatement
    @AccountId bigint,
    @FromDate  date,
    @ToDate    date
AS
BEGIN
    SET NOCOUNT ON;
    IF NOT EXISTS (SELECT 1 FROM dbo.Accounts WHERE AccountId = @AccountId)
    BEGIN
        RAISERROR('Account %d not found', 16, 1, @AccountId);
        RETURN 1;
    END

    SELECT t.TxnId, t.ValueDate, t.TxnType, t.Amount, t.ChannelCode,
           SUM(CASE WHEN t.TxnType = 'CR' THEN t.Amount ELSE -t.Amount END)
               OVER (ORDER BY t.BookingTs, t.TxnId ROWS UNBOUNDED PRECEDING) AS RunningTotal
    FROM dbo.Transactions t WITH (NOLOCK)
    WHERE t.AccountId = @AccountId AND t.ValueDate BETWEEN @FromDate AND @ToDate
    ORDER BY t.BookingTs, t.TxnId;
    RETURN 0;
END
GO

CREATE OR ALTER PROCEDURE dbo.usp_EndOfDay
    @BusinessDate date
AS
BEGIN
    SET NOCOUNT ON;

    SELECT CurrencyCode, TxnType, COUNT(*) AS TxnCount, SUM(Amount) AS Total
    INTO #DailyTotals
    FROM dbo.Transactions
    WHERE ValueDate = @BusinessDate
    GROUP BY CurrencyCode, TxnType;

    -- refresh available balance from ledger balance
    UPDATE a
       SET a.AvailableBalance = a.Balance
      FROM dbo.Accounts a
      JOIN dbo.Branches b ON b.BranchCode = a.BranchCode
     WHERE a.Status = 'A';

    IF DATEDIFF(day, @BusinessDate, GETDATE()) > 1
        PRINT 'Warning: end of day is running late';

    SELECT CurrencyCode, TxnType, TxnCount, Total FROM #DailyTotals ORDER BY CurrencyCode, TxnType;
END
GO

CREATE OR ALTER PROCEDURE dbo.usp_SearchTransactions
    @AccountId bigint,
    @Channel   varchar(10) = NULL,
    @SortBy    varchar(30) = 'BookingTs'
AS
BEGIN
    SET NOCOUNT ON;
    DECLARE @sql nvarchar(max);
    SET @sql = N'SELECT TxnId, Amount, ChannelCode FROM dbo.Transactions WHERE AccountId = '
             + CAST(@AccountId AS nvarchar(20));
    IF @Channel IS NOT NULL
        SET @sql = @sql + N' AND ChannelCode = ''' + @Channel + N'''';
    SET @sql = @sql + N' ORDER BY ' + @SortBy;
    EXEC (@sql);
END
GO

CREATE OR ALTER PROCEDURE dbo.usp_FlagDormantAccounts
AS
BEGIN
    UPDATE dbo.Accounts SET Status = 'D'
     WHERE Status = 'A'
       AND AccountId NOT IN (SELECT AccountId FROM dbo.Transactions
                             WHERE BookingTs > DATEADD(day, -365, SYSDATETIMEOFFSET()));
    IF @@ERROR <> 0
        RETURN 1;
    RETURN 0;
END
GO

CREATE OR ALTER TRIGGER dbo.trg_Transactions_Audit ON dbo.Transactions
AFTER INSERT
AS
BEGIN
    SET NOCOUNT ON;
    INSERT INTO dbo.AuditTrail (TableName, RecordId, Action)
    SELECT N'Transactions', TxnId, 'I' FROM inserted;
END
GO

CREATE OR ALTER VIEW dbo.vw_AccountBalances AS
SELECT CurrencyCode, BranchCode, COUNT(*) AS Accounts, SUM(Balance) AS Balance
FROM dbo.Accounts
GROUP BY CurrencyCode, BranchCode;
GO
